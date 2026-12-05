"""Milestone 1 foundation tests for GNU Octave LSP and OctaveClient."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from octave_lsp.octave import (
    OctaveClient,
    OctaveNotFoundError,
    encode_octave_utf8_expr,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LSP_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-lsp")


def _encode_lsp_message(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


def _read_lsp_message(stream: Any) -> dict[str, Any]:
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            raise EOFError("Unexpected EOF reading LSP headers")
        if line in (b"\r\n", b"\n"):
            break
        decoded = line.decode("ascii").strip()
        if ":" in decoded:
            key, val = decoded.split(":", 1)
            headers[key.strip().lower()] = val.strip()

    content_length = int(headers["content-length"])
    body = stream.read(content_length)
    if len(body) != content_length:
        raise EOFError("Truncated LSP message body")
    return json.loads(body.decode("utf-8"))


def test_lsp_stdio_lifecycle_and_octave_connection(tmp_path: Path) -> None:
    """Spawn octave-lsp over STDIO and verify real initialize/sync/shutdown/exit."""
    proc = subprocess.Popen(
        [LSP_BIN, "--stdio", "--log-level", "DEBUG"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    try:
        # 1. Initialize
        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "processId": None,
                        "rootUri": tmp_path.as_uri(),
                        "capabilities": {},
                        "clientInfo": {"name": "pytest-client", "version": "1.0"},
                    },
                }
            )
        )
        proc.stdin.flush()

        init_resp = _read_lsp_message(proc.stdout)
        assert init_resp["id"] == 1
        assert "error" not in init_resp
        result = init_resp["result"]
        assert result["serverInfo"]["name"] == "octave-lsp"
        assert "textDocumentSync" in result["capabilities"]

        # 2. Initialized notification -> expect window/logMessage confirming Octave
        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "method": "initialized",
                    "params": {},
                }
            )
        )
        proc.stdin.flush()

        log_msg = _read_lsp_message(proc.stdout)
        assert log_msg["method"] == "window/logMessage"
        assert "GNU Octave" in log_msg["params"]["message"]

        # 3. Document open / change / close
        doc_uri = (tmp_path / "sample.m").as_uri()
        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": doc_uri,
                            "languageId": "octave",
                            "version": 1,
                            "text": "x = 1:10;\ny = sin(x);\n",
                        }
                    },
                }
            )
        )
        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": doc_uri, "version": 2},
                        "contentChanges": [{"text": "x = 1:20;\ny = cos(x);\n"}],
                    },
                }
            )
        )
        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didClose",
                    "params": {"textDocument": {"uri": doc_uri}},
                }
            )
        )

        # 4. Shutdown + exit
        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "shutdown",
                    "params": None,
                }
            )
        )
        proc.stdin.flush()

        shutdown_resp = _read_lsp_message(proc.stdout)
        while shutdown_resp.get("id") != 2:
            shutdown_resp = _read_lsp_message(proc.stdout)
        assert shutdown_resp["id"] == 2
        assert "error" not in shutdown_resp

        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "method": "exit",
                    "params": None,
                }
            )
        )
        proc.stdin.flush()
        proc.stdin.close()

        exit_code = proc.wait(timeout=10)
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
        assert exit_code == 0
        assert "Starting octave-lsp" in stderr_text
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_lsp_handles_missing_octave_gracefully(tmp_path: Path) -> None:
    """Server must initialize and warn cleanly when Octave executable is missing."""
    proc = subprocess.Popen(
        [LSP_BIN, "--stdio", "--octave-path", "nonexistent-octave-binary-xyz"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None

    try:
        proc.stdin.write(
            _encode_lsp_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "processId": None,
                        "rootUri": tmp_path.as_uri(),
                        "capabilities": {},
                    },
                }
            )
        )
        proc.stdin.flush()

        init_resp = _read_lsp_message(proc.stdout)
        assert init_resp["id"] == 1
        assert "result" in init_resp

        proc.stdin.write(
            _encode_lsp_message(
                {"jsonrpc": "2.0", "method": "initialized", "params": {}}
            )
        )
        proc.stdin.flush()

        messages = [_read_lsp_message(proc.stdout), _read_lsp_message(proc.stdout)]
        methods = {m["method"] for m in messages}
        assert "window/logMessage" in methods
        assert "window/showMessage" in methods
        assert any("was not found" in m["params"]["message"] for m in messages)

        proc.stdin.write(
            _encode_lsp_message({"jsonrpc": "2.0", "id": 2, "method": "shutdown"})
        )
        proc.stdin.flush()
        shutdown_resp = _read_lsp_message(proc.stdout)
        assert shutdown_resp["id"] == 2

        proc.stdin.write(_encode_lsp_message({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_octave_client_probe_and_serialized_eval() -> None:
    """Verify persistent OctaveClient probe, safe string encoding, and concurrency."""

    async def _run() -> None:
        client = OctaveClient()
        info = await client.start()
        assert info.supported is True
        assert info.version_tuple[0] >= 6
        assert client.is_running is True

        tricky = "hello 'world' $(echo unsafe) \\ \"line1\nline2\""
        expr = encode_octave_utf8_expr(tricky)
        results = await asyncio.gather(
            client.evaluate("printf('A:%d', 1 + 2);"),
            client.evaluate(f"printf('B:%s', {expr});"),
            client.evaluate("printf('C:%d', exist('sin'));"),
        )
        assert results[0].strip() == "A:3"
        assert results[1].strip() == f"B:{tricky}"
        assert results[2].strip() == "C:5"

        await client.stop()
        assert client.is_running is False

    asyncio.run(_run())


def test_octave_client_missing_binary_raises() -> None:
    """Verify OctaveNotFoundError when configured binary is absent."""

    async def _run() -> None:
        client = OctaveClient(octave_path="definitely-missing-octave-cli")
        with pytest.raises(OctaveNotFoundError):
            await client.probe()

    asyncio.run(_run())
