"""Milestone 4 end-to-end LSP tests for code navigation, references, highlights, and rename."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LSP_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-lsp")


class NavLspClient:
    """Synchronous LSP STDIO client for Milestone 4 navigation testing."""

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

    def request(self, method: str, params: Any) -> Any:
        req_id = self._next_id
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            msg = self.read_message()
            if msg.get("id") == req_id:
                assert "error" not in msg, f"LSP error for {method}: {msg}"
                return msg.get("result")

    def notify(self, method: str, params: Any) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self) -> dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "processId": None,
                "rootUri": self.workspace_dir.as_uri(),
                "workspaceFolders": [
                    {"uri": self.workspace_dir.as_uri(), "name": self.workspace_dir.name}
                ],
                "capabilities": {},
            },
        )
        self.notify("initialized", {})
        return res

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


def _apply_text_edits(text: str, edits: list[dict[str, Any]]) -> str:
    """Apply LSP TextEdits (sorted reverse by position) to `text`."""
    lines = text.splitlines(keepends=True)
    # Compute byte/char offsets via line start indices
    line_starts: list[int] = [0]
    for ln in lines:
        line_starts.append(line_starts[-1] + len(ln))

    def _offset(pos: dict[str, int]) -> int:
        line = pos["line"]
        if line >= len(line_starts):
            return len(text)
        return line_starts[line] + pos["character"]

    ordered = sorted(
        edits,
        key=lambda e: (e["range"]["start"]["line"], e["range"]["start"]["character"]),
        reverse=True,
    )
    buf = text
    for edit in ordered:
        s = _offset(edit["range"]["start"])
        e = _offset(edit["range"]["end"])
        buf = buf[:s] + edit["newText"] + buf[e:]
    return buf


@pytest.fixture()
def nav_lsp(tmp_path: Path):
    (tmp_path / "compute_norm.m").write_text(
        "function nrm = compute_norm(vec, scale)\n"
        "  nrm = sqrt(sum((vec * scale) .^ 2));\n"
        "endfunction\n",
        encoding="utf-8",
    )
    (tmp_path / "FilterBank.m").write_text(
        "classdef FilterBank\n"
        "  properties\n"
        "    gain = 1.0\n"
        "  endproperties\n"
        "  methods\n"
        "    function obj = FilterBank(g)\n"
        "      obj.gain = g;\n"
        "    endfunction\n"
        "    function y = process(obj, sig)\n"
        "      y = sig * obj.gain;\n"
        "    endfunction\n"
        "  endmethods\n"
        "endclassdef\n",
        encoding="utf-8",
    )
    (tmp_path / "caller_a.m").write_text(
        "function out = caller_a(x)\n"
        "  scale = 2;\n"
        "  fb = FilterBank(scale);\n"
        "  val = compute_norm(x, scale);\n"
        "  out = fb.process(val) + local_sub(val);\n"
        "endfunction\n"
        "function r = local_sub(v)\n"
        "  scale = 10;\n"
        "  r = v + scale;\n"
        "endfunction\n",
        encoding="utf-8",
    )
    (tmp_path / "caller_b.m").write_text(
        "function res = caller_b(data)\n"
        "  fb2 = FilterBank(3);\n"
        "  s.gain = 5;\n"
        "  res = compute_norm(data, fb2.gain) + s.gain;\n"
        "endfunction\n",
        encoding="utf-8",
    )

    client = NavLspClient(tmp_path)
    init_res = client.initialize()
    caps = init_res["capabilities"]
    assert caps.get("definitionProvider")
    assert caps.get("referencesProvider")
    assert caps.get("documentHighlightProvider")
    assert caps.get("renameProvider")
    yield client, tmp_path
    client.close()


def test_goto_definition_cross_file_local_nested_class_and_stdlib(
    nav_lsp: tuple[NavLspClient, Path],
) -> None:
    client, tmp_path = nav_lsp
    caller_a_uri = (tmp_path / "caller_a.m").as_uri()
    caller_a_text = (tmp_path / "caller_a.m").read_text(encoding="utf-8")
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": caller_a_uri,
                "languageId": "octave",
                "version": 1,
                "text": caller_a_text,
            }
        },
    )

    # 1. Cross-file function call `compute_norm` on line 3
    def_fn = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": caller_a_uri}, "position": {"line": 3, "character": 10}},
    )
    assert def_fn is not None
    assert def_fn["uri"] == (tmp_path / "compute_norm.m").as_uri()
    assert def_fn["range"]["start"]["line"] == 0

    # 2. Local subfunction `local_sub` on line 4 -> line 6
    def_sub = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": caller_a_uri}, "position": {"line": 4, "character": 28}},
    )
    assert def_sub is not None
    assert def_sub["uri"] == caller_a_uri
    assert def_sub["range"]["start"]["line"] == 6

    # 3. Local variable `scale` inside `caller_a` -> line 1 (NOT line 7 in local_sub!)
    def_var = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": caller_a_uri}, "position": {"line": 3, "character": 25}},
    )
    assert def_var is not None
    assert def_var["uri"] == caller_a_uri
    assert def_var["range"]["start"]["line"] == 1

    # 4. Class method `fb.process` on line 4 -> FilterBank.m line 8
    def_method = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": caller_a_uri}, "position": {"line": 4, "character": 13}},
    )
    assert def_method is not None
    assert def_method["uri"] == (tmp_path / "FilterBank.m").as_uri()
    assert def_method["range"]["start"]["line"] == 8

    # 5. Nested function & Octave stdlib `.m` function in an unsaved buffer
    nested_uri = (tmp_path / "nested_demo.m").as_uri()
    nested_text = (
        "function total = nested_demo(arr)\n"
        "  factor = 4;\n"
        "  function v = inner_step(z)\n"
        "    v = z * factor;\n"
        "  endfunction\n"
        "  total = inner_step(mean(arr));\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": nested_uri,
                "languageId": "octave",
                "version": 1,
                "text": nested_text,
            }
        },
    )

    # `factor` inside `inner_step` resolves to outer `factor` on line 1
    def_captured = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": nested_uri}, "position": {"line": 3, "character": 14}},
    )
    assert def_captured["uri"] == nested_uri
    assert def_captured["range"]["start"]["line"] == 1

    # `inner_step` call resolves to nested declaration on line 2
    def_nested = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": nested_uri}, "position": {"line": 5, "character": 12}},
    )
    assert def_nested["uri"] == nested_uri
    assert def_nested["range"]["start"]["line"] == 2

    # `mean` resolves to Octave's stdlib `mean.m`
    def_stdlib = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": nested_uri}, "position": {"line": 5, "character": 23}},
    )
    assert def_stdlib is not None
    assert def_stdlib["uri"].endswith("/mean.m")


def test_find_references_cross_file_and_scope_isolation(
    nav_lsp: tuple[NavLspClient, Path],
) -> None:
    client, tmp_path = nav_lsp
    caller_a_uri = (tmp_path / "caller_a.m").as_uri()
    caller_b_uri = (tmp_path / "caller_b.m").as_uri()
    norm_uri = (tmp_path / "compute_norm.m").as_uri()
    fb_uri = (tmp_path / "FilterBank.m").as_uri()

    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": caller_a_uri,
                "languageId": "octave",
                "version": 1,
                "text": (tmp_path / "caller_a.m").read_text(encoding="utf-8"),
            }
        },
    )

    # 1. Cross-file references for `compute_norm` (declaration + caller_a + caller_b)
    refs_all = client.request(
        "textDocument/references",
        {
            "textDocument": {"uri": caller_a_uri},
            "position": {"line": 3, "character": 10},
            "context": {"includeDeclaration": True},
        },
    )
    ref_uris = {r["uri"] for r in refs_all}
    assert ref_uris == {norm_uri, caller_a_uri, caller_b_uri}
    assert len(refs_all) == 3

    refs_no_decl = client.request(
        "textDocument/references",
        {
            "textDocument": {"uri": caller_a_uri},
            "position": {"line": 3, "character": 10},
            "context": {"includeDeclaration": False},
        },
    )
    assert len(refs_no_decl) == 2
    assert norm_uri not in {r["uri"] for r in refs_no_decl}

    # 2. Local variable `scale` in `caller_a` must NOT include `scale` in `local_sub` or `compute_norm`
    local_refs = client.request(
        "textDocument/references",
        {
            "textDocument": {"uri": caller_a_uri},
            "position": {"line": 1, "character": 3},
            "context": {"includeDeclaration": True},
        },
    )
    assert all(r["uri"] == caller_a_uri for r in local_refs)
    assert all(r["range"]["start"]["line"] <= 5 for r in local_refs)
    assert len(local_refs) == 3  # line 1 decl, line 2 arg, line 3 arg

    # 3. Class property `gain` in FilterBank.m -> includes FilterBank.m + fb2.gain in caller_b.m, NOT struct `s.gain`!
    fb_text = (tmp_path / "FilterBank.m").read_text(encoding="utf-8")
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": fb_uri, "languageId": "octave", "version": 1, "text": fb_text}},
    )
    gain_refs = client.request(
        "textDocument/references",
        {
            "textDocument": {"uri": fb_uri},
            "position": {"line": 2, "character": 5},
            "context": {"includeDeclaration": True},
        },
    )
    gain_lines_by_uri = [(r["uri"], r["range"]["start"]["line"], r["range"]["start"]["character"]) for r in gain_refs]
    assert any(u == caller_b_uri and ln == 3 and ch == 31 for u, ln, ch in gain_lines_by_uri)
    # `s.gain` on line 2 and line 3 col 43 must NOT be included
    assert not any(u == caller_b_uri and ln == 2 for u, ln, _ in gain_lines_by_uri)
    assert not any(u == caller_b_uri and ln == 3 and ch > 35 for u, ln, ch in gain_lines_by_uri)


def test_document_highlights_read_and_write(
    nav_lsp: tuple[NavLspClient, Path],
) -> None:
    client, tmp_path = nav_lsp
    uri = (tmp_path / "caller_a.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": uri,
                "languageId": "octave",
                "version": 1,
                "text": (tmp_path / "caller_a.m").read_text(encoding="utf-8"),
            }
        },
    )

    highlights = client.request(
        "textDocument/documentHighlight",
        {"textDocument": {"uri": uri}, "position": {"line": 3, "character": 3}},
    )
    # `val`: line 3 col 2 (Write=3), line 4 col 19 (Read=2), line 4 col 38 (Read=2)
    assert len(highlights) == 3
    kinds_by_line = sorted((h["range"]["start"]["line"], h["kind"]) for h in highlights)
    assert kinds_by_line == [(3, 3), (4, 2), (4, 2)]


def test_rename_cross_file_updates_files_and_workspace_index(
    nav_lsp: tuple[NavLspClient, Path],
) -> None:
    client, tmp_path = nav_lsp
    caller_a_path = tmp_path / "caller_a.m"
    caller_b_path = tmp_path / "caller_b.m"
    norm_path = tmp_path / "compute_norm.m"

    caller_a_uri = caller_a_path.as_uri()
    caller_b_uri = caller_b_path.as_uri()
    norm_uri = norm_path.as_uri()

    caller_a_text = caller_a_path.read_text(encoding="utf-8")
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": caller_a_uri, "languageId": "octave", "version": 1, "text": caller_a_text}},
    )

    # 1. Keyword/unresolved symbol cannot be renamed
    prep_bad = client.request(
        "textDocument/prepareRename",
        {"textDocument": {"uri": caller_a_uri}, "position": {"line": 0, "character": 2}},
    )
    assert prep_bad is None

    # 2. Prepare rename on `compute_norm`
    prep_ok = client.request(
        "textDocument/prepareRename",
        {"textDocument": {"uri": caller_a_uri}, "position": {"line": 3, "character": 10}},
    )
    assert prep_ok["placeholder"] == "compute_norm"

    # 3. Cross-file rename `compute_norm` -> `vector_l2_norm`
    ws_edit = client.request(
        "textDocument/rename",
        {
            "textDocument": {"uri": caller_a_uri},
            "position": {"line": 3, "character": 10},
            "newName": "vector_l2_norm",
        },
    )
    changes = ws_edit["changes"]
    assert set(changes.keys()) == {norm_uri, caller_a_uri, caller_b_uri}

    # Apply edits to actual files and notify server (matching editor workflow)
    for uri_str, edits in changes.items():
        path = Path(uri_str.replace("file://", ""))
        updated = _apply_text_edits(path.read_text(encoding="utf-8"), edits)
        path.write_text(updated, encoding="utf-8")
        if uri_str == caller_a_uri:
            client.notify(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": caller_a_uri, "version": 2},
                    "contentChanges": [{"text": updated}],
                },
            )
        else:
            client.notify(
                "workspace/didChangeWatchedFiles",
                {"changes": [{"uri": uri_str, "type": 2}]},
            )

    assert "function nrm = vector_l2_norm(vec, scale)" in norm_path.read_text(encoding="utf-8")
    assert "val = vector_l2_norm(x, scale);" in caller_a_path.read_text(encoding="utf-8")
    assert "res = vector_l2_norm(data, fb2.gain)" in caller_b_path.read_text(encoding="utf-8")

    # Verify workspace index updated after rename
    ws_syms = client.request("workspace/symbol", {"query": "vector_l2_norm"})
    assert any(s["name"] == "vector_l2_norm" for s in ws_syms)
    def_after = client.request(
        "textDocument/definition",
        {"textDocument": {"uri": caller_a_uri}, "position": {"line": 3, "character": 12}},
    )
    assert def_after["uri"] == norm_uri

    # 4. Local variable rename (`scale` in `caller_a` -> `gain_factor`) must NOT touch `local_sub`'s `scale`
    local_edit = client.request(
        "textDocument/rename",
        {
            "textDocument": {"uri": caller_a_uri},
            "position": {"line": 1, "character": 4},
            "newName": "gain_factor",
        },
    )
    assert set(local_edit["changes"].keys()) == {caller_a_uri}
    renamed_a = _apply_text_edits(caller_a_path.read_text(encoding="utf-8"), local_edit["changes"][caller_a_uri])
    assert "gain_factor = 2;" in renamed_a
    assert "scale = 10;" in renamed_a
