"""Milestone 6 end-to-end tests for Octave runtime execution, CLI runner, and DAP debugging."""

from __future__ import annotations

import asyncio
import json
import os
import pty
import select
import subprocess
import termios
import time
from pathlib import Path
from typing import Any

import pytest

from octave_lsp.runner import OctaveRunner

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LSP_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-lsp")
RUN_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-run")
DAP_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-dap")


class JsonRpcClient:
    """Generic Content-Length JSON-RPC STDIO client for both LSP and DAP testing."""

    def __init__(self, cmd: list[str]) -> None:
        self._next_id = 1
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.events: list[dict[str, Any]] = []

    def send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        body = json.dumps(payload).encode("utf-8")
        self.proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        self.proc.stdin.flush()

    def read_message(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        headers: dict[str, str] = {}
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise EOFError("Unexpected EOF reading JSON-RPC output")
            if line in (b"\r\n", b"\n"):
                break
            decoded = line.decode("ascii").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        length = int(headers["content-length"])
        body = self.proc.stdout.read(length)
        return json.loads(body.decode("utf-8"))

    def lsp_request(self, method: str, params: Any) -> Any:
        req_id = self._next_id
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            msg = self.read_message()
            if msg.get("id") == req_id:
                assert "error" not in msg, f"LSP error for {method}: {msg}"
                return msg.get("result")
            self.events.append(msg)

    def lsp_notify(self, method: str, params: Any) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def dap_request(self, command: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        seq = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"seq": seq, "type": "request", "command": command}
        if arguments is not None:
            payload["arguments"] = arguments
        self.send(payload)
        while True:
            msg = self.read_message()
            if msg.get("type") == "response" and msg.get("request_seq") == seq:
                assert msg.get("success") is True, f"DAP error for {command}: {msg}"
                return msg.get("body") or {}
            self.events.append(msg)

    def wait_dap_event(self, event_name: str, timeout: float = 10.0) -> dict[str, Any]:
        for idx, evt in enumerate(self.events):
            if evt.get("type") == "event" and evt.get("event") == event_name:
                return self.events.pop(idx)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.read_message()
            if msg.get("type") == "event" and msg.get("event") == event_name:
                return msg
            self.events.append(msg)
        raise TimeoutError(f"Timed out waiting for DAP event '{event_name}'")

    def close(self) -> None:
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=5)


def test_lsp_execute_command_run_file_selection_session_errors_and_cancel(
    tmp_path: Path,
) -> None:
    helper_file = tmp_path / "helper_div.m"
    helper_file.write_text(
        "function y = helper_div(a, b)\n"
        "  if (b == 0)\n"
        "    error('Division by zero in helper_div');\n"
        "  endif\n"
        "  y = a / b;\n"
        "endfunction\n",
        encoding="utf-8",
    )
    script_file = tmp_path / "run_demo.m"
    script_file.write_text(
        "x = 1:4;\n"
        "total = sum(x);\n"
        "printf('SUM=%d\\n', total);\n",
        encoding="utf-8",
    )
    err_script = tmp_path / "fail_demo.m"
    err_script.write_text(
        "val = helper_div(10, 0);\n",
        encoding="utf-8",
    )

    client = JsonRpcClient([LSP_BIN, "--stdio", "--log-level", "WARNING"])
    try:
        init = client.lsp_request(
            "initialize",
            {
                "processId": None,
                "rootUri": tmp_path.as_uri(),
                "workspaceFolders": [{"uri": tmp_path.as_uri(), "name": tmp_path.name}],
                "capabilities": {},
            },
        )
        cmds = init["capabilities"]["executeCommandProvider"]["commands"]
        assert {
            "octave.runFile",
            "octave.runSelection",
            "octave.evalCommand",
            "octave.cancelExecution",
            "octave.resetSession",
        }.issubset(set(cmds))
        client.lsp_notify("initialized", {})

        # 1. CodeLens on script file
        client.lsp_notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": script_file.as_uri(),
                    "languageId": "octave",
                    "version": 1,
                    "text": script_file.read_text(encoding="utf-8"),
                }
            },
        )
        lenses = client.lsp_request(
            "textDocument/codeLens",
            {"textDocument": {"uri": script_file.as_uri()}},
        )
        assert len(lenses) == 1
        assert lenses[0]["command"]["command"] == "octave.runFile"

        # 2. Execute file via workspace/executeCommand
        run_res = client.lsp_request(
            "workspace/executeCommand",
            {"command": "octave.runFile", "arguments": [script_file.as_uri()]},
        )
        assert run_res["ok"] is True
        assert "SUM=10" in run_res["stdout"]

        # 3. Execute selected code reusing persistent session state (`total` still = 10)
        sel_res = client.lsp_request(
            "workspace/executeCommand",
            {
                "command": "octave.runSelection",
                "arguments": [script_file.as_uri(), "doubled = total * 2;\nprintf('DBL=%d\\n', doubled);"],
            },
        )
        assert sel_res["ok"] is True
        assert "DBL=20" in sel_res["stdout"]

        # 4. Reset session clears `total`
        client.lsp_request("workspace/executeCommand", {"command": "octave.resetSession"})
        after_reset = client.lsp_request(
            "workspace/executeCommand",
            {"command": "octave.evalCommand", "arguments": ["disp(exist('total', 'var'));"]},
        )
        assert after_reset["ok"] is True
        assert after_reset["stdout"].strip() == "0"

        # 5. Runtime error across files captures clickable stack frames
        err_res = client.lsp_request(
            "workspace/executeCommand",
            {"command": "octave.runFile", "arguments": [err_script.as_uri()]},
        )
        assert err_res["ok"] is False
        assert "Division by zero" in (err_res["error_message"] or "")
        assert any(f["function"] == "helper_div" and f["line"] == 3 for f in err_res["frames"])
        assert any(str(helper_file) in f["file"] for f in err_res["frames"])

        # 6. Verify static LSP completion continues working cleanly alongside runtime errors
        comp = client.lsp_request(
            "textDocument/completion",
            {"textDocument": {"uri": script_file.as_uri()}, "position": {"line": 1, "character": 11}},
        )
        assert comp is not None
        assert any(i["label"] == "sum" for i in comp["items"])

        client.lsp_request("shutdown", None)
        client.lsp_notify("exit", None)
    finally:
        client.close()


def test_octave_runner_timeout_and_cancellation() -> None:
    async def _run() -> None:
        # 1. Timeout recovery
        runner = OctaveRunner(default_timeout=0.6)
        res_to = await runner.eval_code("while true; pause(0.05); endwhile")
        assert res_to.ok is False
        assert res_to.timed_out is True

        # Runner must recover cleanly on subsequent execution
        res_ok = await runner.eval_code("printf('RECOVERED:%d\\n', 42);")
        assert res_ok.ok is True
        assert "RECOVERED:42" in res_ok.stdout

        # 2. Explicit cancellation via cancel()
        task = asyncio.create_task(runner.eval_code("while true; pause(0.05); endwhile", timeout=10.0))
        await asyncio.sleep(0.3)
        sent = await runner.cancel()
        assert sent is True
        res_cancel = await task
        assert res_cancel.ok is False
        assert res_cancel.cancelled is True

        res_after = await runner.eval_code("printf('AFTER_CANCEL:%d\\n', 7);")
        assert res_after.ok is True
        assert "AFTER_CANCEL:7" in res_after.stdout
        await runner.stop()

    asyncio.run(_run())


def test_octave_run_cli_and_interactive_repl(tmp_path: Path) -> None:
    ok_file = tmp_path / "cli_ok.m"
    ok_file.write_text("disp('CLI_HELLO');\n", encoding="utf-8")
    proc_ok = subprocess.run([RUN_BIN, "file", str(ok_file)], capture_output=True, text=True, timeout=15)
    assert proc_ok.returncode == 0
    assert "CLI_HELLO" in proc_ok.stdout

    bad_file = tmp_path / "cli_bad.m"
    bad_file.write_text("x = 1;\nerror('BOOM');\n", encoding="utf-8")
    proc_bad = subprocess.run([RUN_BIN, "file", str(bad_file)], capture_output=True, text=True, timeout=15)
    assert proc_bad.returncode == 1
    assert "BOOM" in proc_bad.stderr
    assert f"{bad_file}:2:" in proc_bad.stderr

    proc_sel = subprocess.run(
        [RUN_BIN, "selection", "--file", str(ok_file), "--code", "printf('SEL=%d\\n', 3*4);"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_sel.returncode == 0
    assert "SEL=12" in proc_sel.stdout

    # Interactive REPL over PTY
    master_fd, slave_fd = pty.openpty()
    attrs = termios.tcgetattr(slave_fd)
    attrs[3] &= ~termios.ECHO
    termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
    repl_proc = subprocess.Popen(
        [RUN_BIN, "repl", str(tmp_path)],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)
    try:
        time.sleep(0.5)
        os.write(master_fd, b"a = 21 * 2\n")
        time.sleep(0.4)
        out = b""
        while select.select([master_fd], [], [], 0.1)[0]:
            out += os.read(master_fd, 8192)
        assert b"a = 42" in out
        os.write(master_fd, b"quit;\n")
        repl_proc.wait(timeout=5)
    finally:
        os.close(master_fd)
        if repl_proc.poll() is None:
            repl_proc.kill()
            repl_proc.wait(timeout=5)


def test_octave_dap_breakpoints_stepping_stack_and_variables(tmp_path: Path) -> None:
    prog = tmp_path / "dbg_pipeline.m"
    prog.write_text(
        "function res = dbg_pipeline()\n"
        "  cfg.gain = 5;\n"
        "  x = 3;\n"
        "  y = compute_step(x, cfg);\n"
        "  res = y + 1;\n"
        "  printf('RES=%d\\n', res);\n"
        "endfunction\n"
        "function out = compute_step(v, opts)\n"
        "  temp = v * opts.gain;\n"
        "  out = temp + 2;\n"
        "endfunction\n",
        encoding="utf-8",
    )

    dap = JsonRpcClient([DAP_BIN, "--stdio"])
    try:
        caps = dap.dap_request("initialize", {"adapterID": "octave"})
        assert caps["supportsConditionalBreakpoints"] is True
        assert caps["supportsEvaluateForHovers"] is True
        dap.wait_dap_event("initialized")

        dap.dap_request("launch", {"request": "launch", "program": str(prog), "cwd": str(tmp_path)})
        bp_body = dap.dap_request(
            "setBreakpoints",
            {
                "source": {"path": str(prog)},
                "breakpoints": [{"line": 3}, {"line": 9}],
            },
        )
        assert len(bp_body["breakpoints"]) == 2
        assert all(bp["verified"] for bp in bp_body["breakpoints"])

        dap.dap_request("configurationDone")
        stopped1 = dap.wait_dap_event("stopped")
        assert stopped1["body"]["reason"] == "breakpoint"

        # Verify threads & stackTrace at line 3
        threads = dap.dap_request("threads")
        assert threads["threads"][0]["id"] == 1
        st1 = dap.dap_request("stackTrace", {"threadId": 1})
        assert st1["stackFrames"][0]["line"] == 3
        assert st1["stackFrames"][0]["name"] == "dbg_pipeline"

        # Step over (line 3 -> line 4), then stepInto `compute_step`
        dap.dap_request("next", {"threadId": 1})
        dap.wait_dap_event("stopped")
        st2 = dap.dap_request("stackTrace", {"threadId": 1})
        assert st2["stackFrames"][0]["line"] == 4

        dap.dap_request("stepIn", {"threadId": 1})
        dap.wait_dap_event("stopped")
        st_in = dap.dap_request("stackTrace", {"threadId": 1})
        assert len(st_in["stackFrames"]) >= 2
        assert "compute_step" in st_in["stackFrames"][0]["name"]

        # Inspect variables in `compute_step` and parent frame `dbg_pipeline`
        scopes_inner = dap.dap_request("scopes", {"frameId": 0})
        locals_ref = scopes_inner["scopes"][0]["variablesReference"]
        vars_inner = dap.dap_request("variables", {"variablesReference": locals_ref})
        var_map = {v["name"]: v for v in vars_inner["variables"]}
        assert "v" in var_map and "3" in var_map["v"]["value"]
        assert "opts" in var_map and var_map["opts"]["variablesReference"] > 0

        # Expand struct `opts`
        struct_vars = dap.dap_request(
            "variables",
            {"variablesReference": var_map["opts"]["variablesReference"]},
        )
        assert any(sv["name"] == "gain" and "5" in sv["value"] for sv in struct_vars["variables"])

        # Evaluate expression in debug frame & modify variable
        eval_res = dap.dap_request("evaluate", {"expression": "v * opts.gain", "frameId": 0})
        assert "15" in eval_res["result"]
        dap.dap_request("setVariable", {"variablesReference": locals_ref, "name": "v", "value": "10"})

        # Step out back to `dbg_pipeline` and continue to completion
        dap.dap_request("stepOut", {"threadId": 1})
        dap.wait_dap_event("stopped")

        dap.dap_request("continue", {"threadId": 1})
        dap.wait_dap_event("terminated")

        output_events = [
            e["body"]["output"]
            for e in dap.events
            if e.get("type") == "event" and e.get("event") == "output"
        ]
        # v changed from 3 -> 10 => temp = 50, out = 52, res = 53
        assert any("RES=53" in out for out in output_events)

        dap.dap_request("disconnect")
    finally:
        dap.close()
