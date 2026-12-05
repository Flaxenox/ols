"""Milestone 3 end-to-end LSP tests for real-time GNU Octave diagnostics."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LSP_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-lsp")


class DiagLspClient:
    """LSP STDIO client that captures `textDocument/publishDiagnostics` notifications."""

    def __init__(self, workspace_dir: Path) -> None:
        self._next_id = 1
        self.proc = subprocess.Popen(
            [LSP_BIN, "--stdio", "--log-level", "WARNING"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.workspace_dir = workspace_dir
        self.diagnostics_by_uri: dict[str, list[dict[str, Any]]] = {}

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
                raise EOFError("Unexpected EOF reading LSP output")
            if line in (b"\r\n", b"\n"):
                break
            decoded = line.decode("ascii").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        length = int(headers["content-length"])
        body = self.proc.stdout.read(length)
        return json.loads(body.decode("utf-8"))

    def _record_if_diagnostics(self, msg: dict[str, Any]) -> bool:
        if msg.get("method") == "textDocument/publishDiagnostics":
            params = msg["params"]
            self.diagnostics_by_uri[params["uri"]] = params["diagnostics"]
            return True
        return False

    def request(self, method: str, params: Any) -> Any:
        req_id = self._next_id
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            msg = self.read_message()
            self._record_if_diagnostics(msg)
            if msg.get("id") == req_id:
                assert "error" not in msg, f"LSP error for {method}: {msg}"
                return msg.get("result")

    def notify(self, method: str, params: Any) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def wait_for_diagnostics(self, uri: str, predicate=None, timeout: float = 5.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.read_message()
            if self._record_if_diagnostics(msg) and msg["params"]["uri"] == uri:
                diags = msg["params"]["diagnostics"]
                if predicate is None or predicate(diags):
                    return diags
        raise TimeoutError(f"Timed out waiting for diagnostics on {uri}")

    def initialize(self) -> None:
        self.request(
            "initialize",
            {
                "processId": None,
                "rootUri": self.workspace_dir.as_uri(),
                "workspaceFolders": [
                    {"uri": self.workspace_dir.as_uri(), "name": self.workspace_dir.name}
                ],
                "initializationOptions": {"diagnosticsDebounceMs": 40},
                "capabilities": {},
            },
        )
        self.notify("initialized", {})

    def close(self) -> None:
        try:
            self.request("shutdown", None)
            self.notify("exit", None)
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=5)


@pytest.fixture()
def diag_lsp(tmp_path: Path):
    (tmp_path / "ws_helper.m").write_text(
        "function y = ws_helper(x)\n  y = x + 1;\nendfunction\n",
        encoding="utf-8",
    )
    client = DiagLspClient(tmp_path)
    client.initialize()
    yield client, tmp_path
    client.close()


def test_valid_octave_and_dynamic_scripts_produce_no_errors(
    diag_lsp: tuple[DiagLspClient, Path],
) -> None:
    client, tmp_path = diag_lsp

    # 1. Valid function with Octave syntax, array `end`, lambdas, and workspace call
    fn_uri = (tmp_path / "clean_fn.m").as_uri()
    fn_text = (
        "function out = clean_fn(vec)\n"
        "  tail_vals = vec(2:end);\n"
        "  sq = @(t) t .^ 2;\n"
        "  if length(tail_vals) > 0; s = sum(sq(tail_vals)); else s = 0; end\n"
        "  out = ws_helper(s);\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": fn_uri, "languageId": "octave", "version": 1, "text": fn_text}},
    )
    diags = client.wait_for_diagnostics(fn_uri)
    assert diags == [], f"Unexpected diagnostics on valid code: {diags}"

    # 2. Top-level script referencing dynamic workspace variables (must NOT false-positive)
    script_uri = (tmp_path / "dynamic_script.m").as_uri()
    script_text = (
        "result = external_input_matrix * 2;\n"
        "plot(result);\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": script_uri, "languageId": "octave", "version": 1, "text": script_text}},
    )
    script_diags = client.wait_for_diagnostics(script_uri)
    assert not any(d.get("code") in ("undefined-variable", "undefined-function") for d in script_diags)

    # 3. Function using `load` must not false-positive on dynamically loaded variables
    load_uri = (tmp_path / "with_load.m").as_uri()
    load_text = (
        "function y = with_load(fname)\n"
        "  load(fname);\n"
        "  y = loaded_signal * 2;\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": load_uri, "languageId": "octave", "version": 1, "text": load_text}},
    )
    load_diags = client.wait_for_diagnostics(load_uri)
    assert not any(d.get("code") == "undefined-variable" for d in load_diags)


def test_diagnostics_never_execute_user_scripts_or_classdef(
    diag_lsp: tuple[DiagLspClient, Path],
) -> None:
    client, tmp_path = diag_lsp
    sentinel = tmp_path / "should_never_exist.txt"

    # Script with side effect + valid syntax
    script_uri = (tmp_path / "dangerous_script.m").as_uri()
    script_text = (
        f"fid = fopen('{sentinel}', 'w'); fclose(fid);\n"
        "error('MUST NOT RUN');\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": script_uri, "languageId": "octave", "version": 1, "text": script_text}},
    )
    diags = client.wait_for_diagnostics(script_uri)
    assert diags == []
    assert not sentinel.exists()

    # Classdef with side effect in property initializer (must be safely static-checked)
    cls_uri = (tmp_path / "SafeGuard.m").as_uri()
    cls_text = (
        "classdef SafeGuard\n"
        "  properties\n"
        f"    x = system('touch {sentinel}')\n"
        "  endproperties\n"
        "endclassdef\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": cls_uri, "languageId": "octave", "version": 1, "text": cls_text}},
    )
    cls_diags = client.wait_for_diagnostics(cls_uri)
    assert not any(d["severity"] == 1 for d in cls_diags)
    assert not sentinel.exists()


def test_syntax_errors_via_octave_parse_file_and_static_checks(
    diag_lsp: tuple[DiagLspClient, Path],
) -> None:
    client, tmp_path = diag_lsp

    # 1. Invalid expression
    err1_uri = (tmp_path / "bad_expr.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": err1_uri,
                "languageId": "octave",
                "version": 1,
                "text": "function y = bad_expr(x)\n  y = x + ;\nendfunction\n",
            }
        },
    )
    d1 = client.wait_for_diagnostics(err1_uri)
    assert any(d["severity"] == 1 and d["range"]["start"]["line"] == 1 for d in d1)

    # 2. Malformed function declaration
    err2_uri = (tmp_path / "bad_fn.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": err2_uri,
                "languageId": "octave",
                "version": 1,
                "text": "function = broken(a)\n  a = 1;\n",
            }
        },
    )
    d2 = client.wait_for_diagnostics(err2_uri)
    assert any(d["severity"] == 1 and d["range"]["start"]["line"] == 0 for d in d2)

    # 3. Mismatched block end keyword (`if` closed by `endfor`)
    err3_uri = (tmp_path / "mismatch.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": err3_uri,
                "languageId": "octave",
                "version": 1,
                "text": "if (1 > 0)\n  x = 1;\nendfor\n",
            }
        },
    )
    d3 = client.wait_for_diagnostics(err3_uri)
    assert any(d["severity"] == 1 for d in d3)

    # 4. Unclosed delimiter `[`
    err4_uri = (tmp_path / "unclosed_bracket.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": err4_uri,
                "languageId": "octave",
                "version": 1,
                "text": "a = [1, 2, 3;\n",
            }
        },
    )
    d4 = client.wait_for_diagnostics(err4_uri)
    assert any(d["severity"] == 1 for d in d4)


def test_semantic_and_lint_warnings(diag_lsp: tuple[DiagLspClient, Path]) -> None:
    client, tmp_path = diag_lsp
    uri = (tmp_path / "expected_name.m").as_uri()
    source = (
        "function y = wrong_name(a)\n"
        "  unused_val = 42;\n"
        "  if (a = 5)\n"
        "    y = nonexistent_octave_fn(a);\n"
        "    return;\n"
        "    dead_code = 1;\n"
        "  endif\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": uri, "languageId": "octave", "version": 1, "text": source}},
    )
    diags = client.wait_for_diagnostics(uri)
    codes = {d.get("code") for d in diags}
    assert "function-name-mismatch" in codes
    assert "unused-variable" in codes
    assert "assignment-in-condition" in codes
    assert "undefined-function" in codes
    assert "unreachable-code" in codes


def test_unsaved_buffer_incremental_updates_and_close_clears(
    diag_lsp: tuple[DiagLspClient, Path],
) -> None:
    client, tmp_path = diag_lsp
    uri = (tmp_path / "live_edit.m").as_uri()

    # Open with syntax error in unsaved buffer (file does not exist on disk)
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": uri,
                "languageId": "octave",
                "version": 1,
                "text": "function y = live_edit(x)\n  y = x * ;\nendfunction\n",
            }
        },
    )
    d_bad = client.wait_for_diagnostics(uri)
    assert any(d["severity"] == 1 for d in d_bad)

    # Fix the syntax error via incremental didChange
    client.notify(
        "textDocument/didChange",
        {
            "textDocument": {"uri": uri, "version": 2},
            "contentChanges": [{"text": "function y = live_edit(x)\n  y = x * 2;\nendfunction\n"}],
        },
    )
    d_good = client.wait_for_diagnostics(uri, predicate=lambda ds: not any(d["severity"] == 1 for d in ds))
    assert d_good == []

    # Close document -> diagnostics cleared
    client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
    d_closed = client.wait_for_diagnostics(uri, predicate=lambda ds: ds == [])
    assert d_closed == []
