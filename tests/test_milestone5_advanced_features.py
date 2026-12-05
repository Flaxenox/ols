"""Milestone 5 end-to-end LSP tests for code actions, formatting, semantic tokens, and folding."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from octave_lsp.semantic_tokens import TOKEN_MODIFIERS, TOKEN_TYPES

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LSP_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-lsp")


class AdvLspClient:
    """LSP STDIO client for Milestone 5 testing (also captures publishDiagnostics)."""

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

    def wait_for_diagnostics(self, uri: str, timeout: float = 5.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.read_message()
            if msg.get("method") == "textDocument/publishDiagnostics" and msg["params"]["uri"] == uri:
                return msg["params"]["diagnostics"]
        raise TimeoutError(f"Timed out waiting for diagnostics on {uri}")

    def initialize(self) -> dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "processId": None,
                "rootUri": self.workspace_dir.as_uri(),
                "workspaceFolders": [
                    {"uri": self.workspace_dir.as_uri(), "name": self.workspace_dir.name}
                ],
                "initializationOptions": {"diagnosticsDebounceMs": 30},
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


def _apply_edits(text: str, edits: list[dict[str, Any]]) -> str:
    lines = text.splitlines(keepends=True)
    starts = [0]
    for ln in lines:
        starts.append(starts[-1] + len(ln))

    def _off(pos: dict[str, int]) -> int:
        ln = pos["line"]
        if ln >= len(starts):
            return len(text)
        return starts[ln] + pos["character"]

    ordered = sorted(
        edits,
        key=lambda e: (e["range"]["start"]["line"], e["range"]["start"]["character"]),
        reverse=True,
    )
    buf = text
    for edit in ordered:
        buf = buf[: _off(edit["range"]["start"])] + edit["newText"] + buf[_off(edit["range"]["end"]) :]
    return buf


def _decode_semantic_tokens(
    text: str, data: list[int]
) -> list[tuple[str, str, list[str], int, int]]:
    lines = text.splitlines()
    out: list[tuple[str, str, list[str], int, int]] = []
    line = 0
    col = 0
    for i in range(0, len(data), 5):
        dl, ds, length, t_idx, mod_mask = data[i : i + 5]
        line += dl
        col = ds if dl > 0 else col + ds
        lexeme = lines[line][col : col + length]
        mods = [m for bit, m in enumerate(TOKEN_MODIFIERS) if mod_mask & (1 << bit)]
        out.append((lexeme, TOKEN_TYPES[t_idx], mods, line, col))
    return out


@pytest.fixture()
def adv_lsp(tmp_path: Path):
    client = AdvLspClient(tmp_path)
    init_res = client.initialize()
    caps = init_res["capabilities"]
    assert caps.get("codeActionProvider")
    assert caps.get("documentFormattingProvider")
    assert caps.get("documentRangeFormattingProvider")
    assert caps.get("semanticTokensProvider")
    assert caps.get("foldingRangeProvider")
    yield client, tmp_path
    client.close()


def test_document_and_range_formatting_idempotent_and_syntax_safe(
    adv_lsp: tuple[AdvLspClient, Path],
) -> None:
    client, tmp_path = adv_lsp
    uri = (tmp_path / "format_demo.m").as_uri()
    messy = (
        "# header comment\n"
        "function y=format_demo(x,n)\n"
        "A=[1 -2 3;\n"
        "4 5 6];\n"
        "y=-x;\n"
        "if(n>0)\n"
        "for k=1:n\n"
        "y=y+A(1,1);   % inline note\n"
        "endfor\n"
        "else\n"
        "y=0;\n"
        "endif\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": uri, "languageId": "octave", "version": 1, "text": messy}},
    )

    edits = client.request(
        "textDocument/formatting",
        {
            "textDocument": {"uri": uri},
            "options": {"tabSize": 2, "insertSpaces": True, "insertFinalNewline": True},
        },
    )
    assert len(edits) == 1
    formatted = _apply_edits(messy, edits)

    expected = (
        "# header comment\n"
        "function y = format_demo(x, n)\n"
        "  A = [1 -2 3;\n"
        "    4 5 6];\n"
        "  y = -x;\n"
        "  if (n > 0)\n"
        "    for k = 1:n\n"
        "      y = y + A(1, 1);  % inline note\n"
        "    endfor\n"
        "  else\n"
        "    y = 0;\n"
        "  endif\n"
        "endfunction\n"
    )
    assert formatted == expected

    # Idempotency check: formatting the already formatted buffer returns zero edits
    client.notify(
        "textDocument/didChange",
        {
            "textDocument": {"uri": uri, "version": 2},
            "contentChanges": [{"text": formatted}],
        },
    )
    second_edits = client.request(
        "textDocument/formatting",
        {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
    )
    assert second_edits == []

    # Verify formatted result produces zero syntax errors
    diags = client.wait_for_diagnostics(uri)
    assert not any(d["severity"] == 1 for d in diags)

    # Range formatting: format only lines 6..8 inside messy code with 4-space indent
    range_uri = (tmp_path / "range_demo.m").as_uri()
    range_src = (
        "function z=range_demo(a)\n"
        "  z=a;\n"
        "if (a>1)\n"
        "z=a+2;\n"
        "endif\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": range_uri, "languageId": "octave", "version": 1, "text": range_src}},
    )
    range_edits = client.request(
        "textDocument/rangeFormatting",
        {
            "textDocument": {"uri": range_uri},
            "range": {"start": {"line": 2, "character": 0}, "end": {"line": 4, "character": 5}},
            "options": {"tabSize": 2, "insertSpaces": True},
        },
    )
    after_range = _apply_edits(range_src, range_edits)
    lines_after = after_range.splitlines()
    # Line 0 untouched (`z=range_demo`), lines 2..4 formatted in context
    assert lines_after[0] == "function z=range_demo(a)"
    assert lines_after[2] == "  if (a > 1)"
    assert lines_after[3] == "    z = a + 2;"
    assert lines_after[4] == "  endif"


def test_semantic_tokens_classify_octave_constructs(
    adv_lsp: tuple[AdvLspClient, Path],
) -> None:
    client, tmp_path = adv_lsp
    uri = (tmp_path / "sem_demo.m").as_uri()
    src = (
        "% doc comment\n"
        "function y = sem_demo(alpha)\n"
        "  s.field = 'hi';\n"
        "  y = linspace(0, alpha, 5) + s.field(1);\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": uri, "languageId": "octave", "version": 1, "text": src}},
    )

    res = client.request("textDocument/semanticTokens/full", {"textDocument": {"uri": uri}})
    decoded = _decode_semantic_tokens(src, res["data"])
    by_lexeme = {(lex, ttype): mods for lex, ttype, mods, _, _ in decoded}

    assert ("% doc comment", "comment") in by_lexeme
    assert ("function", "keyword") in by_lexeme
    assert ("endfunction", "keyword") in by_lexeme
    assert ("sem_demo", "function") in by_lexeme
    assert "declaration" in by_lexeme[("sem_demo", "function")]
    assert ("alpha", "parameter") in by_lexeme
    assert ("field", "property") in by_lexeme
    assert ("'hi'", "string") in by_lexeme
    assert ("linspace", "function") in by_lexeme
    assert "defaultLibrary" in by_lexeme[("linspace", "function")]
    assert ("5", "number") in by_lexeme
    assert ("+", "operator") in by_lexeme


def test_folding_ranges_nested_blocks_classes_and_comments(
    adv_lsp: tuple[AdvLspClient, Path],
) -> None:
    client, tmp_path = adv_lsp
    uri = (tmp_path / "FoldClass.m").as_uri()
    src = (
        "% Line 1 comment\n"
        "% Line 2 comment\n"
        "classdef FoldClass\n"
        "  properties\n"
        "    data\n"
        "  endproperties\n"
        "  methods\n"
        "    function out = compute(obj, x)\n"
        "      if (x > 0)\n"
        "        out = [\n"
        "          1, 2;\n"
        "          3, 4\n"
        "        ];\n"
        "      endif\n"
        "    endfunction\n"
        "  endmethods\n"
        "endclassdef\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": uri, "languageId": "octave", "version": 1, "text": src}},
    )

    folds = client.request("textDocument/foldingRange", {"textDocument": {"uri": uri}})
    fold_pairs = {(f["startLine"], f["endLine"], f.get("kind")) for f in folds}

    assert (0, 1, "comment") in fold_pairs
    assert (2, 16, "region") in fold_pairs   # classdef
    assert (3, 5, "region") in fold_pairs    # properties
    assert (6, 15, "region") in fold_pairs   # methods
    assert (7, 14, "region") in fold_pairs   # compute function
    assert (8, 13, "region") in fold_pairs   # if block
    assert (9, 12, "region") in fold_pairs   # multiline matrix


def test_quick_fixes_and_refactorings_resolve_diagnostics(
    adv_lsp: tuple[AdvLspClient, Path],
) -> None:
    client, tmp_path = adv_lsp
    uri = (tmp_path / "fix_target.m").as_uri()
    broken = (
        "function y = wrong_fn(x, unused_p)\n"
        "  unused_v = 99;\n"
        "  if (x = 5)\n"
        "    y = linspce(0, x, 3)\n"
        "    return;\n"
        "    dead_stmt = 1;\n"
        "  end\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {"textDocument": {"uri": uri, "languageId": "octave", "version": 1, "text": broken}},
    )

    diags = client.wait_for_diagnostics(uri)
    codes = {d.get("code") for d in diags}
    assert {
        "function-name-mismatch",
        "unused-parameter",
        "unused-variable",
        "assignment-in-condition",
        "undefined-function",
        "missing-semicolon",
        "unreachable-code",
    }.issubset(codes)

    actions = client.request(
        "textDocument/codeAction",
        {
            "textDocument": {"uri": uri},
            "range": {"start": {"line": 6, "character": 2}, "end": {"line": 6, "character": 5}},
            "context": {"diagnostics": diags},
        },
    )
    titles = {a["title"]: a for a in actions}

    assert "Rename function to 'fix_target' to match filename" in titles
    assert "Replace unused parameter with '~'" in titles
    assert "Remove unused assignment 'unused_v'" in titles
    assert "Replace '=' with '=='" in titles
    assert "Replace 'linspce' with 'linspace'" in titles
    assert "Add trailing ';'" in titles
    assert "Remove unreachable statement" in titles
    assert "Convert 'end' to 'endif'" in titles

    # Apply all preferred QuickFix edits + Convert 'end' to 'endif' and verify resulting code
    all_edits: list[dict[str, Any]] = []
    for title in (
        "Rename function to 'fix_target' to match filename",
        "Replace unused parameter with '~'",
        "Remove unused assignment 'unused_v'",
        "Replace '=' with '=='",
        "Replace 'linspce' with 'linspace'",
        "Add trailing ';'",
        "Remove unreachable statement",
        "Convert 'end' to 'endif'",
    ):
        all_edits.extend(titles[title]["edit"]["changes"][uri])

    fixed = _apply_edits(broken, all_edits)
    client.notify(
        "textDocument/didChange",
        {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": fixed}]},
    )
    diags_after = client.wait_for_diagnostics(uri)
    assert diags_after == [], f"Expected zero diagnostics after applying quick fixes, got: {diags_after}"
