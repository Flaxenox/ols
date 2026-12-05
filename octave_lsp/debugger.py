"""Debug Adapter Protocol (DAP) server for GNU Octave via PTY debugger control."""

from __future__ import annotations

import argparse
import json
import logging
import os
import pty
import re
import select
import signal
import subprocess
import sys
import termios
import threading
import uuid
from pathlib import Path
from typing import Any

from octave_lsp.octave import encode_octave_utf8_expr, resolve_octave_executable
from octave_lsp.parser import parse_document

logger = logging.getLogger("octave_dap")

_NORMAL_PROMPT_RE = re.compile(r"octave:\d+>\s*$")
_DEBUG_PROMPT_RE = re.compile(r"debug>\s*$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _resolve_dbstop_target(file_path: Path, line_1based: int) -> str:
    """Resolve `stem` or `stem>subfunction` for `dbstop` at `line_1based`."""
    stem = file_path.stem
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return stem
    parsed = parse_document(text)
    if not parsed.functions:
        return stem
    main_fn = parsed.functions[0]
    line_0 = max(0, line_1based - 1)
    for fn in parsed.all_functions():
        if fn.range.start.line <= line_0 <= fn.range.end.line:
            if fn is main_fn:
                return stem
            return f"{stem}>{fn.name}"
    return stem


class _OctavePtySession:
    """Interactive PTY wrapper driving GNU Octave's CLI debugger (`debug>`)."""

    def __init__(self, octave_path: str = "octave-cli", cwd: Path | None = None) -> None:
        self._octave_path = octave_path
        self._cwd = cwd
        self._master_fd: int | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self.in_debug = False

    def start(self) -> None:
        exe = resolve_octave_executable(self._octave_path)
        master_fd, slave_fd = pty.openpty()
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

        self._proc = subprocess.Popen(
            [
                exe,
                "--no-gui",
                "--quiet",
                "--no-history",
                "--no-init-file",
                "--no-line-editing",
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=str(self._cwd) if self._cwd and self._cwd.is_dir() else None,
            close_fds=True,
        )
        os.close(slave_fd)
        self._master_fd = master_fd
        self._read_until_prompt(timeout=10.0)
        self.eval_command(
            "more('off'); warning('off', 'backtrace'); ignore_function_time_stamp('all');",
            timeout=5.0,
        )

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def send_interrupt(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass

    def close(self) -> None:
        import time

        proc = self._proc
        fd = self._master_fd
        self._proc = None
        self._master_fd = None
        if fd is not None:
            try:
                if proc is not None and proc.poll() is None:
                    if self.in_debug:
                        os.write(fd, b"\ndbquit;\n")
                        time.sleep(0.1)
                    os.write(fd, b"quit;\n")
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        if proc is not None:
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _read_until_prompt(self, timeout: float = 30.0) -> tuple[str, str]:
        """Read PTY output until `octave:N>` or `debug>` prompt appears.

        Returns `(clean_output, prompt_kind)` where `prompt_kind` is `"debug"`,
        `"normal"`, or `"eof"`.
        """
        assert self._master_fd is not None
        buf = bytearray()
        import time

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for Octave debugger prompt.")
            ready, _, _ = select.select([self._master_fd], [], [], min(0.1, remaining))
            if not ready:
                if self._proc is not None and self._proc.poll() is not None:
                    text = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).replace("\r\n", "\n")
                    return (text, "eof")
                continue
            try:
                chunk = os.read(self._master_fd, 8192)
            except OSError:
                text = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).replace("\r\n", "\n")
                return (text, "eof")
            if not chunk:
                text = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).replace("\r\n", "\n")
                return (text, "eof")
            buf.extend(chunk)
            text = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).replace("\r\n", "\n")
            tail = text.splitlines()[-1] if text.splitlines() else text
            if _DEBUG_PROMPT_RE.search(tail):
                self.in_debug = True
                clean = _DEBUG_PROMPT_RE.sub("", text).rstrip("\n")
                return (clean, "debug")
            if _NORMAL_PROMPT_RE.search(tail):
                self.in_debug = False
                clean = _NORMAL_PROMPT_RE.sub("", text).rstrip("\n")
                return (clean, "normal")

    def eval_command(self, command: str, timeout: float = 30.0) -> tuple[str, str]:
        """Send one command line to Octave PTY and wait for next prompt."""
        with self._lock:
            if self._master_fd is None or not self.is_alive():
                return ("", "eof")
            os.write(self._master_fd, (command.rstrip("\n") + "\n").encode("utf-8"))
            return self._read_until_prompt(timeout=timeout)


class OctaveDapServer:
    """Debug Adapter Protocol (DAP) STDIO server backed by GNU Octave's CLI debugger."""

    def __init__(self, stdin_stream: Any = None, stdout_stream: Any = None) -> None:
        self._in = stdin_stream or sys.stdin.buffer
        self._out = stdout_stream or sys.stdout.buffer
        self._write_lock = threading.Lock()
        self._seq = 1
        self._running = True

        self._session: _OctavePtySession | None = None
        self._program: Path | None = None
        self._cwd: Path | None = None
        self._launch_args: list[str] = []
        self._stop_on_entry = False
        self._octave_path = "octave-cli"
        self._entry_bp_target: str | None = None
        self._pending_breakpoints: dict[str, list[dict[str, Any]]] = {}
        self._active_bp_targets: dict[str, set[str]] = {}
        self._struct_handles: dict[int, str] = {}
        self._next_var_ref = 3000
        self._active_frame_idx = 0
        self._run_thread: threading.Thread | None = None

    def _send_message(self, msg: dict[str, Any]) -> None:
        with self._write_lock:
            msg["seq"] = self._seq
            self._seq += 1
            body = json.dumps(msg).encode("utf-8")
            header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
            self._out.write(header + body)
            self._out.flush()

    def _send_response(
        self, req: dict[str, Any], body: dict[str, Any] | None = None, success: bool = True, message: str = ""
    ) -> None:
        resp: dict[str, Any] = {
            "type": "response",
            "request_seq": req["seq"],
            "success": success,
            "command": req["command"],
        }
        if body is not None:
            resp["body"] = body
        if not success and message:
            resp["message"] = message
        self._send_message(resp)

    def _send_event(self, event: str, body: dict[str, Any] | None = None) -> None:
        evt: dict[str, Any] = {"type": "event", "event": event}
        if body is not None:
            evt["body"] = body
        self._send_message(evt)

    def _emit_output(self, text: str, category: str = "stdout") -> None:
        if not text:
            return
        if not text.endswith("\n"):
            text += "\n"
        self._send_event("output", {"category": category, "output": text})

    def _read_message(self) -> dict[str, Any] | None:
        headers: dict[str, str] = {}
        while True:
            line = self._in.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            decoded = line.decode("ascii", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if "content-length" not in headers:
            return None
        length = int(headers["content-length"])
        body = self._in.read(length)
        if len(body) < length:
            return None
        return json.loads(body.decode("utf-8"))

    def run(self) -> int:
        try:
            while self._running:
                msg = self._read_message()
                if msg is None:
                    break
                if msg.get("type") == "request":
                    self._handle_request(msg)
        finally:
            if self._session is not None:
                self._session.close()
        return 0

    def _handle_request(self, req: dict[str, Any]) -> None:
        cmd = req.get("command", "")
        args = req.get("arguments") or {}
        try:
            handler = getattr(self, f"_cmd_{cmd}", None)
            if handler is None:
                self._send_response(
                    req,
                    success=False,
                    message=f"DAP command '{cmd}' is not supported by GNU Octave adapter.",
                )
                return
            handler(req, args)
        except Exception as exc:
            logger.exception("DAP error handling %s", cmd)
            self._send_response(req, success=False, message=str(exc))

    def _cmd_initialize(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        self._send_response(
            req,
            body={
                "supportsConfigurationDoneRequest": True,
                "supportsEvaluateForHovers": True,
                "supportsSetVariable": True,
                "supportsConditionalBreakpoints": True,
                "supportsTerminateRequest": True,
                "supportsStepBack": False,
                "supportsFunctionBreakpoints": False,
                "supportsDataBreakpoints": False,
            },
        )
        self._send_event("initialized")

    def _cmd_launch(self, req: dict[str, Any], args: dict[str, Any]) -> None:
        program_str = args.get("program")
        if not isinstance(program_str, str) or not program_str.strip():
            self._send_response(req, success=False, message="Missing 'program' path in launch config.")
            return
        program = Path(program_str).resolve()
        if not program.is_file():
            self._send_response(req, success=False, message=f"Program file not found: {program}")
            return

        self._program = program
        cwd_str = args.get("cwd")
        self._cwd = Path(cwd_str).resolve() if isinstance(cwd_str, str) and cwd_str.strip() else program.parent
        raw_args = args.get("args")
        self._launch_args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        self._stop_on_entry = bool(args.get("stopOnEntry", False))
        self._octave_path = str(args.get("octavePath") or "octave-cli")

        self._session = _OctavePtySession(octave_path=self._octave_path, cwd=self._cwd)
        self._session.start()

        cwd_expr = encode_octave_utf8_expr(str(self._cwd))
        prog_dir_expr = encode_octave_utf8_expr(str(program.parent))
        self._session.eval_command(f"cd({cwd_expr}); addpath({cwd_expr}); addpath({prog_dir_expr});")

        self._send_response(req)

    def _apply_breakpoints_for_file(self, file_path: str, specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        assert self._session is not None
        p = Path(file_path).resolve()
        dir_expr = encode_octave_utf8_expr(str(p.parent))
        self._session.eval_command(f"addpath({dir_expr});")

        # Clear previously set targets for this file
        for prev_target in self._active_bp_targets.get(str(p), set()):
            self._session.eval_command(f"try; dbclear('in', '{prev_target}'); catch; end_try_catch;")
        self._active_bp_targets[str(p)] = set()

        verified_bps: list[dict[str, Any]] = []
        for spec in specs:
            line_no = int(spec.get("line", 1))
            target = _resolve_dbstop_target(p, line_no)
            self._active_bp_targets[str(p)].add(target)
            cond = spec.get("condition")
            if isinstance(cond, str) and cond.strip():
                cond_expr = encode_octave_utf8_expr(cond.strip())
                cmd = f"__rline = dbstop('in', '{target}', 'at', '{line_no}', 'if', {cond_expr}); printf('__BP__:%d\\n', __rline(1)); clear __rline;"
            else:
                cmd = f"__rline = dbstop('in', '{target}', 'at', '{line_no}'); printf('__BP__:%d\\n', __rline(1)); clear __rline;"
            out, _ = self._session.eval_command(cmd)
            m = re.search(r"__BP__:(\d+)", out)
            if m:
                verified_bps.append({"verified": True, "line": int(m.group(1)), "source": {"path": str(p)}})
            else:
                verified_bps.append({"verified": False, "line": line_no, "message": out.strip() or "Failed to set breakpoint."})
        return verified_bps

    def _cmd_setBreakpoints(self, req: dict[str, Any], args: dict[str, Any]) -> None:
        source = args.get("source") or {}
        src_path = source.get("path")
        if not isinstance(src_path, str):
            self._send_response(req, body={"breakpoints": []})
            return

        specs = args.get("breakpoints") or []
        if not specs and isinstance(args.get("lines"), list):
            specs = [{"line": int(ln)} for ln in args["lines"]]

        resolved_path = str(Path(src_path).resolve())
        self._pending_breakpoints[resolved_path] = specs

        if self._session is not None and self._session.is_alive():
            bps = self._apply_breakpoints_for_file(resolved_path, specs)
        else:
            bps = [{"verified": True, "line": int(s.get("line", 1))} for s in specs]
        self._send_response(req, body={"breakpoints": bps})

    def _cmd_configurationDone(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        if self._session is None or self._program is None:
            self._send_response(req, success=False, message="Debug session not launched.")
            return

        # Apply any breakpoints registered prior to configurationDone
        for fpath, specs in list(self._pending_breakpoints.items()):
            self._apply_breakpoints_for_file(fpath, specs)

        entry_target = _resolve_dbstop_target(self._program, 1)
        if self._stop_on_entry:
            self._entry_bp_target = entry_target
            self._session.eval_command(f"dbstop in {entry_target} at 1;")

        self._send_response(req)

        prog_expr = encode_octave_utf8_expr(str(self._program))
        prog_text = self._program.read_text(encoding="utf-8", errors="replace")
        parsed_prog = parse_document(prog_text)
        if parsed_prog.functions and not parsed_prog.classes:
            args_str = ", ".join(self._launch_args)
            exec_stmt = f"{self._program.stem}({args_str});"
        else:
            exec_stmt = f"run({prog_expr});"

        def _execute_target() -> None:
            assert self._session is not None
            out, state = self._session.eval_command(exec_stmt, timeout=3600.0)
            self._handle_execution_pause_or_exit(out, state, reason="entry" if self._stop_on_entry else "breakpoint")

        self._run_thread = threading.Thread(target=_execute_target, daemon=True)
        self._run_thread.start()

    def _handle_execution_pause_or_exit(self, out: str, state: str, reason: str) -> None:
        if out.strip():
            # Strip Octave's "stopped in ... \n <line>: ..." header noise or show user output
            user_lines = [
                ln for ln in out.splitlines()
                if not ln.startswith("stopped in ") and not re.match(r"^\d+:\s", ln)
            ]
            if user_lines:
                self._emit_output("\n".join(user_lines))

        if state == "debug":
            if reason == "entry" and self._entry_bp_target and self._session:
                self._session.eval_command(f"try; dbclear in {self._entry_bp_target} at 1; catch; end_try_catch;")
                self._entry_bp_target = None
            self._active_frame_idx = 0
            self._struct_handles.clear()
            self._send_event(
                "stopped",
                {"reason": reason, "threadId": 1, "allThreadsStopped": True},
            )
        else:
            self._send_event("exited", {"exitCode": 0})
            self._send_event("terminated")

    def _cmd_threads(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        self._send_response(req, body={"threads": [{"id": 1, "name": "Octave Main"}]})

    def _cmd_stackTrace(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        if self._session is None or not self._session.in_debug:
            self._send_response(req, body={"stackFrames": [], "totalFrames": 0})
            return

        token = uuid.uuid4().hex
        code = (
            f"[__st_{token}, __idx_{token}] = dbstack(); "
            f"for __i_{token} = 1:numel(__st_{token}), "
            f"__f_{token} = __st_{token}(__i_{token}); "
            f"printf('__FRAME__|%s|%s|%d|%d\\n', __f_{token}.file, __f_{token}.name, __f_{token}.line, __f_{token}.column); "
            "endfor; "
            f"clear __st_{token} __idx_{token} __i_{token} __f_{token};"
        )
        out, _ = self._session.eval_command(code, timeout=5.0)
        frames: list[dict[str, Any]] = []
        for idx, line in enumerate(out.splitlines()):
            if line.startswith("__FRAME__|"):
                parts = line.split("|", 4)
                if len(parts) == 5:
                    fpath, fn_name, ln_s, col_s = parts[1], parts[2], parts[3], parts[4]
                    src_obj = {"name": Path(fpath).name, "path": fpath} if fpath else None
                    frame: dict[str, Any] = {
                        "id": idx,
                        "name": fn_name or "<script>",
                        "line": max(1, int(ln_s)),
                        "column": max(1, int(col_s)),
                    }
                    if src_obj:
                        frame["source"] = src_obj
                    frames.append(frame)

        self._send_response(req, body={"stackFrames": frames, "totalFrames": len(frames)})

    def _cmd_scopes(self, req: dict[str, Any], args: dict[str, Any]) -> None:
        frame_id = int(args.get("frameId", 0))
        self._send_response(
            req,
            body={
                "scopes": [
                    {
                        "name": "Locals",
                        "presentationHint": "locals",
                        "variablesReference": 1000 + frame_id,
                        "expensive": False,
                    },
                    {
                        "name": "Globals",
                        "variablesReference": 2000,
                        "expensive": True,
                    },
                ]
            },
        )

    def _inspect_octave_variables(self, who_args: str, struct_expr: str | None = None) -> list[dict[str, Any]]:
        assert self._session is not None
        token = uuid.uuid4().hex
        if struct_expr is not None:
            code = (
                f"__s_{token} = {struct_expr}; "
                f"__fn_{token} = fieldnames(__s_{token}); "
                f"for __i_{token} = 1:numel(__fn_{token}), "
                f"__k_{token} = __fn_{token}{{" + f"__i_{token}" + "}; "
                f"__v_{token} = __s_{token}.(__k_{token}); "
                f"__cls_{token} = class(__v_{token}); "
                f"__sz_{token} = sprintf('%dx', size(__v_{token}))(1:end-1); "
                f"__pv_{token} = strtrim(evalc('disp(__v_{token});')); "
                f"__pv_{token} = strrep(__pv_{token}, sprintf('\\n'), ' '); "
                f"if (length(__pv_{token}) > 120), __pv_{token} = [__pv_{token}(1:117) '...']; endif; "
                f"printf('__VAR__|%s|%s|%s|%s\\n', __k_{token}, __cls_{token}, __sz_{token}, __pv_{token}); "
                "endfor; "
                f"clear __s_{token} __fn_{token} __i_{token} __k_{token} __v_{token} __cls_{token} __sz_{token} __pv_{token};"
            )
        else:
            code = (
                f"__w_{token} = who({who_args}); "
                f"for __i_{token} = 1:numel(__w_{token}), "
                f"__n_{token} = __w_{token}{{" + f"__i_{token}" + "}; "
                f"if (strncmp(__n_{token}, '__', 2)), continue; endif; "
                "try, "
                f"__v_{token} = eval(__n_{token}); "
                f"__cls_{token} = class(__v_{token}); "
                f"__sz_{token} = sprintf('%dx', size(__v_{token}))(1:end-1); "
                f"if (isstruct(__v_{token}) && isscalar(__v_{token})), "
                f"__pv_{token} = sprintf('<struct %s>', __sz_{token}); "
                "else, "
                f"__pv_{token} = strtrim(evalc('disp(__v_{token});')); "
                f"__pv_{token} = strrep(__pv_{token}, sprintf('\\n'), ' '); "
                f"if (length(__pv_{token}) > 120), __pv_{token} = [__pv_{token}(1:117) '...']; endif; "
                "endif; "
                f"printf('__VAR__|%s|%s|%s|%s\\n', __n_{token}, __cls_{token}, __sz_{token}, __pv_{token}); "
                "catch, "
                "end_try_catch; "
                "endfor; "
                f"clear __w_{token} __i_{token} __n_{token} __v_{token} __cls_{token} __sz_{token} __pv_{token};"
            )

        out, _ = self._session.eval_command(code, timeout=5.0)
        variables: list[dict[str, Any]] = []
        for line in out.splitlines():
            if not line.startswith("__VAR__|"):
                continue
            parts = line.split("|", 4)
            if len(parts) != 5:
                continue
            name, cls_name, sz, preview = parts[1], parts[2], parts[3], parts[4]
            var_ref = 0
            if cls_name == "struct" and sz == "1x1":
                var_ref = self._next_var_ref
                self._next_var_ref += 1
                self._struct_handles[var_ref] = f"{struct_expr}.{name}" if struct_expr else name
            variables.append(
                {
                    "name": name,
                    "value": preview or f"<{sz} {cls_name}>",
                    "type": f"{sz} {cls_name}",
                    "variablesReference": var_ref,
                }
            )
        return variables

    def _select_frame(self, frame_id: int) -> None:
        if self._session is None or not self._session.in_debug:
            return
        delta = frame_id - self._active_frame_idx
        if delta > 0:
            self._session.eval_command(f"dbup {delta};", timeout=3.0)
        elif delta < 0:
            self._session.eval_command(f"dbdown {-delta};", timeout=3.0)
        self._active_frame_idx = frame_id

    def _cmd_variables(self, req: dict[str, Any], args: dict[str, Any]) -> None:
        if self._session is None or not self._session.in_debug:
            self._send_response(req, body={"variables": []})
            return
        ref = int(args.get("variablesReference", 0))
        if ref == 2000:
            vars_list = self._inspect_octave_variables("'global'")
        elif ref >= 3000 and ref in self._struct_handles:
            vars_list = self._inspect_octave_variables("", struct_expr=self._struct_handles[ref])
        else:
            if 1000 <= ref < 2000:
                self._select_frame(ref - 1000)
            vars_list = self._inspect_octave_variables("")
        self._send_response(req, body={"variables": vars_list})

    def _cmd_evaluate(self, req: dict[str, Any], args: dict[str, Any]) -> None:
        if self._session is None or not self._session.is_alive():
            self._send_response(req, success=False, message="No active Octave debug session.")
            return
        if self._session.in_debug and "frameId" in args and args["frameId"] is not None:
            self._select_frame(int(args["frameId"]))
        expr = str(args.get("expression", "")).strip()
        if not expr:
            self._send_response(req, body={"result": "", "variablesReference": 0})
            return
        encoded = encode_octave_utf8_expr(expr)
        token = uuid.uuid4().hex
        code = (
            "try, "
            f"__ev_{token} = eval({encoded}); "
            f"printf('__TYPE__:%s\\n', class(__ev_{token})); "
            f"disp(__ev_{token}); "
            "catch __err, "
            "printf('__ERR__:%s\\n', __err.message); "
            "end_try_catch; "
            f"clear __ev_{token} __err;"
        )
        out, _ = self._session.eval_command(code, timeout=5.0)
        vtype = ""
        val_lines: list[str] = []
        for line in out.splitlines():
            if line.startswith("__TYPE__:"):
                vtype = line[9:].strip()
            elif line.startswith("__ERR__:"):
                self._send_response(req, success=False, message=line[8:].strip())
                return
            else:
                val_lines.append(line)
        self._send_response(
            req,
            body={
                "result": "\n".join(val_lines).strip(),
                "type": vtype,
                "variablesReference": 0,
            },
        )

    def _cmd_setVariable(self, req: dict[str, Any], args: dict[str, Any]) -> None:
        if self._session is None or not self._session.in_debug:
            self._send_response(req, success=False, message="Debugger is not paused.")
            return
        name = str(args.get("name", "")).strip()
        val_expr = str(args.get("value", "")).strip()
        if not re.match(r"^[A-Za-z_]\w*$", name):
            self._send_response(req, success=False, message=f"Invalid variable name '{name}'.")
            return
        out, _ = self._session.eval_command(f"{name} = {val_expr}; disp({name});", timeout=5.0)
        if out.startswith("error:"):
            self._send_response(req, success=False, message=out)
            return
        self._send_response(req, body={"value": out.strip(), "variablesReference": 0})

    def _step_command(self, req: dict[str, Any], oct_cmd: str, reason: str) -> None:
        if self._session is None or not self._session.in_debug:
            self._send_response(req, success=False, message="Debugger is not paused.")
            return
        self._send_response(req)

        def _do_step() -> None:
            assert self._session is not None
            out, state = self._session.eval_command(oct_cmd, timeout=3600.0)
            self._handle_execution_pause_or_exit(out, state, reason=reason)

        threading.Thread(target=_do_step, daemon=True).start()

    def _cmd_next(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        self._step_command(req, "dbstep", "step")

    def _cmd_stepIn(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        self._step_command(req, "dbstep in", "step")

    def _cmd_stepOut(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        self._step_command(req, "dbstep out", "step")

    def _cmd_continue(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        if self._session is None or not self._session.in_debug:
            self._send_response(req, body={"allThreadsContinued": True})
            return
        self._send_response(req, body={"allThreadsContinued": True})

        def _do_cont() -> None:
            assert self._session is not None
            out, state = self._session.eval_command("dbcont", timeout=3600.0)
            self._handle_execution_pause_or_exit(out, state, reason="breakpoint")

        threading.Thread(target=_do_cont, daemon=True).start()

    def _cmd_pause(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        if self._session is not None:
            self._session.send_interrupt()
        self._send_response(req)

    def _cmd_disconnect(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        if self._session is not None:
            self._session.close()
        self._running = False
        self._send_response(req)

    def _cmd_terminate(self, req: dict[str, Any], _args: dict[str, Any]) -> None:
        if self._session is not None:
            self._session.close()
        self._running = False
        self._send_response(req)
        self._send_event("terminated")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="octave-dap", description="GNU Octave DAP server.")
    parser.add_argument("--stdio", action="store_true", help="Communicate over STDIO (default).")
    parser.add_argument("--log-level", default="WARNING")
    args = parser.parse_args(argv)

    logging.basicConfig(
        stream=sys.stderr,
        level=getattr(logging, args.log_level.upper(), logging.WARNING),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    return OctaveDapServer().run()


if __name__ == "__main__":
    raise SystemExit(main())
