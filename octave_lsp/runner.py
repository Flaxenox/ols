"""Isolated GNU Octave runtime execution engine, output capture, and CLI runner."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import signal
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from octave_lsp.octave import (
    OctaveError,
    OctaveNotFoundError,
    encode_octave_utf8_expr,
    resolve_octave_executable,
)

logger = logging.getLogger(__name__)

_NEAR_LINE_RE = re.compile(
    r"(?:near|at)\s+line\s+(\d+)(?:,\s*column\s+(\d+))?\s+(?:of|in)\s+file\s+([^\r\n]+)",
    re.IGNORECASE,
)
_CALLED_FROM_RE = re.compile(
    r"^\s*([A-Za-z_<>.\w]+)\s+at\s+line\s+(\d+)\s+column\s+(\d+)\s*$"
)
_ERROR_LINE_RE = re.compile(r"^(?:error|parse error):\s*(.+)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class RuntimeStackFrame:
    """Clickable source location parsed from an Octave runtime/syntax error."""

    file: str
    function: str
    line: int  # 1-based line
    column: int  # 1-based column

    def format_clickable(self) -> str:
        loc = f"{self.file}:{self.line}:{self.column}" if self.file else f"line {self.line}:{self.column}"
        if self.function:
            return f"{loc} (in {self.function})"
        return loc


@dataclass(slots=True)
class RuntimeResult:
    """Structured result of executing an Octave file, selection, or command."""

    ok: bool
    stdout: str
    stderr: str
    error_message: str | None = None
    frames: list[RuntimeStackFrame] = field(default_factory=list)
    elapsed_ms: float = 0.0
    cancelled: bool = False
    timed_out: bool = False

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["frames"] = [asdict(f) for f in self.frames]
        return data


def parse_octave_runtime_errors(
    stderr_text: str, default_file: str = ""
) -> tuple[str | None, list[RuntimeStackFrame]]:
    """Extract primary error message and clickable stack frames from Octave stderr."""
    if not stderr_text.strip():
        return (None, [])

    error_lines: list[str] = []
    frames: list[RuntimeStackFrame] = []
    in_called_from = False

    for raw in stderr_text.splitlines():
        stripped = raw.strip()
        if stripped == "error: called from":
            in_called_from = True
            continue

        if in_called_from:
            m_cf = _CALLED_FROM_RE.match(raw)
            if m_cf:
                fn_name = m_cf.group(1)
                line_no = int(m_cf.group(2))
                col_no = int(m_cf.group(3))
                frames.append(
                    RuntimeStackFrame(
                        file=default_file,
                        function=fn_name,
                        line=line_no,
                        column=col_no,
                    )
                )
                continue
            elif stripped:
                in_called_from = False

        m_near = _NEAR_LINE_RE.search(stripped)
        if m_near:
            line_no = int(m_near.group(1))
            col_no = int(m_near.group(2)) if m_near.group(2) else 1
            file_path = m_near.group(3).strip().rstrip(".")
            frames.append(
                RuntimeStackFrame(
                    file=file_path or default_file,
                    function="",
                    line=line_no,
                    column=col_no,
                )
            )
            error_lines.append(stripped)
            continue

        m_err = _ERROR_LINE_RE.match(stripped)
        if m_err:
            error_lines.append(m_err.group(1).strip())

    if not error_lines and not frames:
        return (None, [])

    summary = "\n".join(error_lines).strip() if error_lines else stderr_text.strip()
    return (summary, frames)


class OctaveRunner:
    """Persistent, cancellable GNU Octave execution session isolated from the LSP worker."""

    def __init__(
        self,
        octave_path: str = "octave-cli",
        default_timeout: float = 30.0,
    ) -> None:
        self._octave_path = octave_path
        self._default_timeout = default_timeout
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._cancelled = False
        self._added_paths: set[str] = set()

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def configure(self, octave_path: str, timeout: float | None = None) -> bool:
        changed = octave_path != self._octave_path
        self._octave_path = octave_path
        if timeout is not None and timeout > 0:
            self._default_timeout = timeout
        return changed

    async def start(self) -> None:
        async with self._lock:
            await self._ensure_started_locked()

    async def reset(self) -> None:
        """Restart the persistent Octave runtime session, clearing all workspace variables."""
        async with self._lock:
            await self._stop_locked()
            self._added_paths.clear()
            await self._ensure_started_locked()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def cancel(self) -> bool:
        """Interrupt any currently executing Octave computation cleanly."""
        proc = self._process
        if proc is None or proc.returncode is not None:
            return False
        self._cancelled = True
        try:
            proc.send_signal(signal.SIGINT)
            return True
        except ProcessLookupError:
            return False

    async def _ensure_started_locked(self) -> None:
        if self.is_running:
            return
        exe = resolve_octave_executable(self._octave_path)
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--no-gui",
            "--no-init-file",
            "--no-history",
            "--quiet",
            "--no-line-editing",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._process = proc
        self._added_paths.clear()
        await self._exec_locked(
            "more('off'); PS1(''); PS2('');",
            timeout=10.0,
        )

    async def _stop_locked(self) -> None:
        proc = self._process
        self._process = None
        if proc is None:
            return
        if proc.returncode is None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.write(b"quit;\n")
                    await proc.stdin.drain()
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                proc.kill()
                await proc.wait()

    async def run_file(
        self,
        file_path: Path,
        cwd: Path | None = None,
        timeout: float | None = None,
    ) -> RuntimeResult:
        """Execute a `.m` file in the persistent Octave session."""
        target = file_path.resolve()
        if not target.is_file():
            return RuntimeResult(
                ok=False,
                stdout="",
                stderr=f"File not found: {target}",
                error_message=f"File not found: {target}",
            )

        work_dir = (cwd or target.parent).resolve()
        dir_expr = encode_octave_utf8_expr(str(work_dir))
        file_expr = encode_octave_utf8_expr(str(target))
        from octave_lsp.parser import parse_document

        parsed = parse_document(target.read_text(encoding="utf-8", errors="replace"))
        if parsed.functions and not parsed.classes and not parsed.functions[0].params:
            run_stmt = f"{target.stem}();"
        else:
            run_stmt = f"run({file_expr});"
        code = (
            f"cd({dir_expr});\n"
            f"addpath({dir_expr});\n"
            f"{run_stmt}\n"
        )
        return await self.eval_code(
            code,
            default_file=str(target),
            timeout=timeout,
        )

    async def run_selection(
        self,
        code: str,
        file_path: Path | None = None,
        cwd: Path | None = None,
        timeout: float | None = None,
    ) -> RuntimeResult:
        """Execute selected Octave code inside the persistent runtime session."""
        if not code.strip():
            return RuntimeResult(ok=True, stdout="", stderr="")

        work_dir = cwd or (file_path.parent if file_path else None)
        prefix = ""
        if work_dir is not None and work_dir.is_dir():
            dir_expr = encode_octave_utf8_expr(str(work_dir.resolve()))
            prefix = f"cd({dir_expr}); addpath({dir_expr});\n"

        # Execute via eval() of UTF-8 encoded string or direct block wrapped in try/catch
        # Direct execution preserves persistent session variables cleanly!
        return await self.eval_code(
            prefix + code,
            default_file=str(file_path.resolve()) if file_path else "<selection>",
            timeout=timeout,
        )

    async def eval_code(
        self,
        code: str,
        default_file: str = "",
        timeout: float | None = None,
    ) -> RuntimeResult:
        """Run Octave statements and capture separated stdout, stderr, and parsed errors."""
        eff_timeout = timeout if timeout is not None else self._default_timeout
        t0 = time.monotonic()

        async with self._lock:
            self._cancelled = False
            try:
                await self._ensure_started_locked()
            except OctaveNotFoundError as exc:
                return RuntimeResult(
                    ok=False,
                    stdout="",
                    stderr=str(exc),
                    error_message=str(exc),
                )

            try:
                stdout_str, stderr_str, had_error = await self._exec_locked(
                    code, timeout=eff_timeout
                )
            except TimeoutError:
                elapsed = (time.monotonic() - t0) * 1000.0
                await self._stop_locked()
                if self._cancelled:
                    return RuntimeResult(
                        ok=False,
                        stdout="",
                        stderr="Execution cancelled.",
                        error_message="Execution cancelled by user.",
                        elapsed_ms=elapsed,
                        cancelled=True,
                    )
                return RuntimeResult(
                    ok=False,
                    stdout="",
                    stderr=f"Execution timed out after {eff_timeout:.1f}s.",
                    error_message=f"Execution timed out after {eff_timeout:.1f}s.",
                    elapsed_ms=elapsed,
                    timed_out=True,
                )
            except OctaveError as exc:
                elapsed = (time.monotonic() - t0) * 1000.0
                await self._stop_locked()
                return RuntimeResult(
                    ok=False,
                    stdout="",
                    stderr=str(exc),
                    error_message=str(exc),
                    elapsed_ms=elapsed,
                    cancelled=self._cancelled,
                )

            elapsed = (time.monotonic() - t0) * 1000.0
            if self._cancelled:
                return RuntimeResult(
                    ok=False,
                    stdout=stdout_str,
                    stderr=stderr_str,
                    error_message="Execution cancelled.",
                    elapsed_ms=elapsed,
                    cancelled=True,
                )

            err_msg, frames = parse_octave_runtime_errors(
                stderr_str, default_file=default_file
            )
            ok = not had_error and err_msg is None
            return RuntimeResult(
                ok=ok,
                stdout=stdout_str,
                stderr=stderr_str,
                error_message=err_msg,
                frames=frames,
                elapsed_ms=elapsed,
            )

    async def _exec_locked(self, code: str, timeout: float) -> tuple[str, str, bool]:
        proc = self._process
        if (
            proc is None
            or proc.stdin is None
            or proc.stdout is None
            or proc.stderr is None
            or proc.returncode is not None
        ):
            raise OctaveError("Octave runtime process is not running.")

        token = uuid.uuid4().hex
        start_out = f"__OCTAVE_RUN_START_{token}__"
        end_out = f"__OCTAVE_RUN_END_{token}__"
        err_flag = f"__OCTAVE_RUN_ERR_{token}__"
        end_err = f"__OCTAVE_RUN_STDERR_END_{token}__"

        code_expr = encode_octave_utf8_expr(code)
        err_var = f"__lsp_run_err_{token}__"
        k_var = f"__lsp_k_{token}__"
        sf_var = f"__lsp_sf_{token}__"
        payload = (
            f"printf('\\n{start_out}\\n'); fflush(stdout);\n"
            f"__octave_lsp_err_{token}__ = false;\n"
            "try\n"
            f"  eval({code_expr});\n"
            f"catch {err_var}\n"
            f"  __octave_lsp_err_{token}__ = true;\n"
            f"  fprintf(stderr, 'error: %s\\n', {err_var}.message);\n"
            f"  if (!isempty({err_var}.stack))\n"
            "    fprintf(stderr, 'error: called from\\n');\n"
            f"    for {k_var} = 1:numel({err_var}.stack)\n"
            f"      {sf_var} = {err_var}.stack({k_var});\n"
            f"      fprintf(stderr, '    %s at line %d column %d\\n', {sf_var}.name, {sf_var}.line, {sf_var}.column);\n"
            f"      if (!isempty({sf_var}.file))\n"
            f"        fprintf(stderr, 'near line %d, column %d of file %s\\n', {sf_var}.line, {sf_var}.column, {sf_var}.file);\n"
            "      endif\n"
            "    endfor\n"
            "  endif\n"
            "end_try_catch\n"
            f"if (__octave_lsp_err_{token}__); printf('\\n{err_flag}\\n'); endif\n"
            f"clear __octave_lsp_err_{token}__ {err_var} {k_var} {sf_var};\n"
            f"printf('\\n{end_out}\\n'); fflush(stdout);\n"
            f"fprintf(stderr, '\\n{end_err}\\n'); fflush(stderr);\n"
        )

        try:
            proc.stdin.write(payload.encode("utf-8"))
            await proc.stdin.drain()
        except Exception as exc:
            raise OctaveError("Failed writing to Octave runtime stdin.") from exc

        out_lines: list[str] = []
        err_lines: list[str] = []
        capturing_out = False
        had_error = False

        async def _read_stdout() -> None:
            nonlocal capturing_out, had_error
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    raise OctaveError("Octave runtime exited unexpectedly.")
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if start_out in line:
                    capturing_out = True
                    continue
                if err_flag in line:
                    had_error = True
                    continue
                if end_out in line:
                    return
                if capturing_out:
                    out_lines.append(line)

        async def _read_stderr() -> None:
            assert proc.stderr is not None
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    return
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if end_err in line:
                    return
                err_lines.append(line)

        try:
            await asyncio.wait_for(
                asyncio.gather(_read_stdout(), _read_stderr()),
                timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise

        # Trim synthetic leading/trailing empty lines introduced around sentinels
        stdout_text = "\n".join(out_lines).strip("\n")
        stderr_text = "\n".join(err_lines).strip("\n")
        return (stdout_text, stderr_text, had_error)


def _cli_run(argv: list[str] | None = None) -> int:
    """CLI runner (`octave-run`) for Zed tasks and interactive terminal sessions."""
    parser = argparse.ArgumentParser(
        prog="octave-run",
        description="Execute GNU Octave files, selections, or start an interactive REPL.",
    )
    sub = parser.add_subparsers(dest="mode", required=True)

    p_file = sub.add_parser("file", help="Run a .m file through GNU Octave.")
    p_file.add_argument("path", help="Path to the .m file.")
    p_file.add_argument("--octave-path", default="octave-cli")
    p_file.add_argument("--timeout", type=float, default=60.0)

    p_sel = sub.add_parser("selection", help="Run selected Octave code.")
    p_sel.add_argument("--file", default="", help="Active file path for working directory context.")
    p_sel.add_argument("--code", default=None, help="Code to execute (reads stdin if omitted).")
    p_sel.add_argument("--octave-path", default="octave-cli")
    p_sel.add_argument("--timeout", type=float, default=60.0)

    p_repl = sub.add_parser("repl", help="Launch an interactive GNU Octave REPL.")
    p_repl.add_argument("cwd", nargs="?", default=".", help="Working directory for the session.")
    p_repl.add_argument("--octave-path", default="octave-cli")

    args = parser.parse_args(argv)
    if args.mode == "repl":
        exe = resolve_octave_executable(args.octave_path)
        target_dir = Path(args.cwd).resolve()
        if target_dir.is_dir():
            os.chdir(target_dir)
        os.execvp(exe, [exe, "--no-gui", "--quiet"])
        return 0

    async def _run_async() -> RuntimeResult:
        runner = OctaveRunner(octave_path=args.octave_path, default_timeout=args.timeout)
        try:
            if args.mode == "file":
                return await runner.run_file(Path(args.path))
            code = args.code if args.code is not None else sys.stdin.read()
            fpath = Path(args.file) if args.file else None
            return await runner.run_selection(code, file_path=fpath)
        finally:
            await runner.stop()

    result = asyncio.run(_run_async())
    if result.stdout:
        sys.stdout.write(result.stdout + "\n")
    if result.stderr:
        sys.stderr.write(result.stderr + "\n")
    if not result.ok and result.frames:
        sys.stderr.write("\nStack trace:\n")
        for frame in result.frames:
            sys.stderr.write(f"  {frame.format_clickable()}\n")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(_cli_run())
