"""GNU Octave CLI process management and safe serialized communication."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import uuid
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"GNU Octave,\s+version\s+(\d+)\.(\d+)\.(\d+)")
_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class OctaveError(Exception):
    """Base exception for GNU Octave communication errors."""


class OctaveNotFoundError(OctaveError):
    """Raised when the configured Octave executable cannot be found."""


class OctaveUnsupportedVersionError(OctaveError):
    """Raised when the installed Octave version is older than supported."""


class OctaveTimeoutError(OctaveError):
    """Raised when an Octave CLI request exceeds its timeout."""


class OctaveProcessCrashedError(OctaveError):
    """Raised when the persistent Octave worker exits unexpectedly."""


@dataclass(frozen=True, slots=True)
class OctaveInfo:
    """Metadata describing the discovered GNU Octave installation."""

    executable: str
    version: str
    version_tuple: tuple[int, int, int]
    supported: bool


def parse_version_output(output: str) -> tuple[str, tuple[int, int, int]] | None:
    """Extract semantic version string and tuple from `octave-cli --version`."""
    match = _VERSION_RE.search(output) or _SEMVER_RE.search(output)
    if not match:
        return None
    parts = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return f"{parts[0]}.{parts[1]}.{parts[2]}", parts


def encode_octave_utf8_expr(text: str) -> str:
    """Encode arbitrary Python text as a safe Octave byte-vector expression.

    Passing user-controlled file paths or source text via byte arrays avoids all
    shell and Octave string-quoting injection issues.
    """
    raw = text.encode("utf-8")
    if not raw:
        return "''"
    byte_list = ",".join(str(b) for b in raw)
    return f"native2unicode(uint8([{byte_list}]), 'UTF-8')"


def resolve_octave_executable(configured_path: str) -> str:
    """Resolve the Octave CLI executable path or raise OctaveNotFoundError."""
    resolved = shutil.which(configured_path)
    if resolved is None:
        raise OctaveNotFoundError(
            f"GNU Octave executable '{configured_path}' was not found in PATH."
        )
    return resolved


async def probe_octave(
    configured_path: str = "octave-cli",
    timeout: float = 5.0,
    min_major: int = 6,
) -> OctaveInfo:
    """Verify GNU Octave availability and parse its version without running user code."""
    executable = resolve_octave_executable(configured_path)
    proc = await asyncio.create_subprocess_exec(
        executable,
        "--version",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise OctaveTimeoutError(
            f"Timed out checking GNU Octave version after {timeout:.1f}s."
        ) from exc

    combined = (stdout_bytes + b"\n" + stderr_bytes).decode("utf-8", errors="replace")
    parsed = parse_version_output(combined)
    if parsed is None:
        raise OctaveError(
            f"Could not determine GNU Octave version from '{executable} --version'."
        )
    version_str, version_tuple = parsed
    supported = version_tuple[0] >= min_major
    return OctaveInfo(
        executable=executable,
        version=version_str,
        version_tuple=version_tuple,
        supported=supported,
    )


class OctaveClient:
    """Persistent, serialized GNU Octave worker for non-executing introspection."""

    def __init__(
        self,
        octave_path: str = "octave-cli",
        request_timeout: float = 10.0,
        startup_timeout: float = 10.0,
        min_octave_major: int = 6,
    ) -> None:
        self._octave_path = octave_path
        self._request_timeout = request_timeout
        self._startup_timeout = startup_timeout
        self._min_octave_major = min_octave_major
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._info: OctaveInfo | None = None

    @property
    def info(self) -> OctaveInfo | None:
        """Return metadata about the probed Octave installation, if available."""
        return self._info

    @property
    def is_running(self) -> bool:
        """Return True if the persistent Octave subprocess is alive."""
        return self._process is not None and self._process.returncode is None

    def configure(
        self,
        octave_path: str,
        request_timeout: float,
        startup_timeout: float,
        min_octave_major: int,
    ) -> bool:
        """Update client settings. Returns True if executable changed and restart is needed."""
        changed = octave_path != self._octave_path
        self._octave_path = octave_path
        self._request_timeout = request_timeout
        self._startup_timeout = startup_timeout
        self._min_octave_major = min_octave_major
        if changed:
            self._info = None
        return changed

    async def probe(self) -> OctaveInfo:
        """Probe the configured Octave binary and cache version info."""
        info = await probe_octave(
            self._octave_path,
            timeout=self._startup_timeout,
            min_major=self._min_octave_major,
        )
        self._info = info
        return info

    async def start(self) -> OctaveInfo:
        """Start (or verify) the persistent non-GUI Octave worker process."""
        async with self._lock:
            return await self._ensure_started_locked()

    async def stop(self) -> None:
        """Terminate the persistent Octave worker process cleanly."""
        async with self._lock:
            await self._stop_locked()

    async def evaluate(self, code: str, timeout: float | None = None) -> str:
        """Execute an internal introspection snippet and return captured stdout.

        Requests are strictly serialized through an async lock using unique
        start/end sentinel markers so concurrent LSP requests never interleave.
        Automatically restarts the worker once if it died unexpectedly.
        """
        effective_timeout = timeout if timeout is not None else self._request_timeout
        async with self._lock:
            for attempt in range(2):
                await self._ensure_started_locked()
                try:
                    return await self._send_locked(code, effective_timeout)
                except OctaveProcessCrashedError:
                    if attempt == 0:
                        logger.warning("Octave worker crashed; restarting worker and retrying once")
                        continue
                    raise
            raise OctaveProcessCrashedError("GNU Octave worker process failed.")

    async def _ensure_started_locked(self) -> OctaveInfo:
        if self._info is None:
            self._info = await probe_octave(
                self._octave_path,
                timeout=self._startup_timeout,
                min_major=self._min_octave_major,
            )
            if not self._info.supported:
                raise OctaveUnsupportedVersionError(
                    f"GNU Octave {self._info.version} is below minimum supported major version "
                    f"{self._min_octave_major}."
                )

        if self.is_running:
            return self._info

        logger.info("Starting persistent Octave worker: %s", self._info.executable)
        proc = await asyncio.create_subprocess_exec(
            self._info.executable,
            "--no-gui",
            "--no-init-file",
            "--no-history",
            "--quiet",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._process = proc

        try:
            # Synchronize until the Octave REPL loop is ready and suppress pager/prompt noise.
            await self._send_locked(
                "more('off'); PS1(''); PS2(''); warning('off', 'backtrace');",
                self._startup_timeout,
            )
        except Exception:
            await self._stop_locked()
            raise

        return self._info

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

    async def _send_locked(self, code: str, timeout: float) -> str:
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdout is None or proc.returncode is not None:
            raise OctaveProcessCrashedError("GNU Octave worker process is not running.")

        token = uuid.uuid4().hex
        start_marker = f"__OCTAVE_LSP_START_{token}__"
        end_marker = f"__OCTAVE_LSP_END_{token}__"

        # Wrap user/internal expression inside try/catch or plain block with explicit markers.
        payload = (
            f"printf('\\n{start_marker}\\n');\n"
            f"{code}\n"
            f"printf('\\n{end_marker}\\n');\n"
            "fflush(stdout);\n"
        )
        try:
            proc.stdin.write(payload.encode("utf-8"))
            await proc.stdin.drain()
        except Exception as exc:
            await self._stop_locked()
            raise OctaveProcessCrashedError("Failed writing to Octave worker stdin.") from exc

        collected: list[str] = []
        capturing = False

        async def _read_until_end() -> str:
            nonlocal capturing
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    raise OctaveProcessCrashedError("GNU Octave worker exited unexpectedly.")
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if start_marker in line:
                    capturing = True
                    continue
                if end_marker in line:
                    return "\n".join(collected)
                if capturing:
                    collected.append(line)

        try:
            return await asyncio.wait_for(_read_until_end(), timeout=timeout)
        except TimeoutError as exc:
            logger.error("Octave worker timed out after %.1fs; restarting worker", timeout)
            await self._stop_locked()
            raise OctaveTimeoutError(
                f"GNU Octave request timed out after {timeout:.1f}s."
            ) from exc
        except OctaveProcessCrashedError:
            await self._stop_locked()
            raise
