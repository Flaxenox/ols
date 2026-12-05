"""Milestone 2 end-to-end LSP tests for completion, signature help, hover, and symbols."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LSP_BIN = str(PROJECT_ROOT / ".venv" / "bin" / "octave-lsp")


class LspClient:
    """Minimal synchronous LSP STDIO test harness."""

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
                "capabilities": {
                    "textDocument": {
                        "completion": {
                            "completionItem": {"snippetSupport": True}
                        }
                    }
                },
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


@pytest.fixture()
def lsp(tmp_path: Path):
    # Create helper workspace files before initialization
    (tmp_path / "helper_compute.m").write_text(
        "% Compute scaled energy.\n"
        "function [energy, peak] = helper_compute(signal, scale = 1.0)\n"
        "  peak = max(abs(signal));\n"
        "  energy = sum(signal .^ 2) * scale;\n"
        "endfunction\n",
        encoding="utf-8",
    )
    (tmp_path / "SignalModel.m").write_text(
        "classdef SignalModel\n"
        "  % Signal container class.\n"
        "  properties\n"
        "    gain = 2.0\n"
        "    label = 'default'\n"
        "  endproperties\n"
        "  methods\n"
        "    function obj = SignalModel(g)\n"
        "      obj.gain = g;\n"
        "    endfunction\n"
        "    function y = apply(obj, x)\n"
        "      y = x * obj.gain;\n"
        "    endfunction\n"
        "  endmethods\n"
        "endclassdef\n",
        encoding="utf-8",
    )
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "samples.csv").write_text("1,2,3\n", encoding="utf-8")

    client = LspClient(tmp_path)
    init_res = client.initialize()
    assert "completionProvider" in init_res["capabilities"]
    assert "signatureHelpProvider" in init_res["capabilities"]
    assert "hoverProvider" in init_res["capabilities"]
    assert "documentSymbolProvider" in init_res["capabilities"]
    assert "workspaceSymbolProvider" in init_res["capabilities"]
    yield client, tmp_path
    client.close()


def test_builtin_completion_and_resolve(lsp: tuple[LspClient, Path]) -> None:
    client, tmp_path = lsp
    main_uri = (tmp_path / "main.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": main_uri,
                "languageId": "octave",
                "version": 1,
                "text": "x = lins\n",
            }
        },
    )

    comp = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": main_uri}, "position": {"line": 0, "character": 8}},
    )
    assert comp is not None
    items = comp["items"]
    linspace_item = next((i for i in items if i["label"] == "linspace"), None)
    assert linspace_item is not None

    resolved = client.request("completionItem/resolve", linspace_item)
    assert resolved["documentation"]["kind"] == "markdown"
    assert "linearly spaced" in resolved["documentation"]["value"].lower()
    assert "linspace" in resolved["detail"]


def test_user_function_variable_struct_class_and_file_completion(
    lsp: tuple[LspClient, Path],
) -> None:
    client, tmp_path = lsp
    script_uri = (tmp_path / "analysis.m").as_uri()
    source = (
        "function out = analysis(input_vec)\n"
        "  local_gain = 3.5;\n"
        "  cfg.alpha = 0.1;\n"
        "  cfg.beta = 0.2;\n"
        "  mdl = SignalModel(2);\n"
        "  helper_\n"
        "  loc\n"
        "  cfg.\n"
        "  mdl.\n"
        "  csvread('da\n"
        "  out = local_gain;\n"
        "endfunction\n"
    )
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": script_uri,
                "languageId": "octave",
                "version": 1,
                "text": source,
            }
        },
    )

    # Workspace function completion
    comp_fn = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": script_uri}, "position": {"line": 5, "character": 9}},
    )
    fn_labels = {i["label"]: i for i in comp_fn["items"]}
    assert "helper_compute" in fn_labels
    assert "helper_compute(signal, scale = 1.0)" in fn_labels["helper_compute"]["detail"]

    # Variable completion (local + parameter)
    comp_var = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": script_uri}, "position": {"line": 6, "character": 5}},
    )
    assert any(i["label"] == "local_gain" for i in comp_var["items"])

    # Struct field completion
    comp_struct = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": script_uri}, "position": {"line": 7, "character": 6}},
    )
    struct_labels = {i["label"] for i in comp_struct["items"]}
    assert {"alpha", "beta"}.issubset(struct_labels)

    # Classdef property and method completion on inferred class instance
    comp_obj = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": script_uri}, "position": {"line": 8, "character": 6}},
    )
    obj_labels = {i["label"] for i in comp_obj["items"]}
    assert {"gain", "label", "apply"}.issubset(obj_labels)

    # File / directory path completion inside csvread('da...')
    comp_file = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": script_uri}, "position": {"line": 9, "character": 13}},
    )
    assert any(i["label"] == "data/" for i in comp_file["items"])


def test_completion_updates_when_file_changes_and_suppresses_comments(
    lsp: tuple[LspClient, Path],
) -> None:
    client, tmp_path = lsp
    doc_uri = (tmp_path / "dynamic.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": doc_uri,
                "languageId": "octave",
                "version": 1,
                "text": "% comment line\nz\n",
            }
        },
    )

    # Comment suppression
    in_comment = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": doc_uri}, "position": {"line": 0, "character": 10}},
    )
    assert in_comment is None

    # Update document adding a new variable -> immediately suggested
    client.notify(
        "textDocument/didChange",
        {
            "textDocument": {"uri": doc_uri, "version": 2},
            "contentChanges": [{"text": "zeta_factor = 42;\nzeta_\n"}],
        },
    )
    after_edit = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": doc_uri}, "position": {"line": 1, "character": 5}},
    )
    assert any(i["label"] == "zeta_factor" for i in after_edit["items"])


def test_signature_help_for_user_and_builtin_functions(
    lsp: tuple[LspClient, Path],
) -> None:
    client, tmp_path = lsp
    uri = (tmp_path / "sigs.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": uri,
                "languageId": "octave",
                "version": 1,
                "text": "helper_compute(sig, \nlinspace(0, 10, \n",
            }
        },
    )

    sig_user = client.request(
        "textDocument/signatureHelp",
        {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 20}},
    )
    assert sig_user is not None
    assert sig_user["activeParameter"] == 1
    assert "helper_compute" in sig_user["signatures"][0]["label"]
    assert [p["label"] for p in sig_user["signatures"][0]["parameters"]] == ["signal", "scale"]

    sig_builtin = client.request(
        "textDocument/signatureHelp",
        {"textDocument": {"uri": uri}, "position": {"line": 1, "character": 16}},
    )
    assert sig_builtin is not None
    assert sig_builtin["activeParameter"] == 2
    assert any("linspace" in s["label"] for s in sig_builtin["signatures"])


def test_hover_documentation_for_builtin_user_and_variable(
    lsp: tuple[LspClient, Path],
) -> None:
    client, tmp_path = lsp
    uri = (tmp_path / "hover_test.m").as_uri()
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": uri,
                "languageId": "octave",
                "version": 1,
                "text": (
                    "function y = hover_test(alpha)\n"
                    "  res = helper_compute(alpha, 2);\n"
                    "  y = linspace(0, res, 5);\n"
                    "endfunction\n"
                ),
            }
        },
    )

    # Hover built-in `linspace`
    hover_builtin = client.request(
        "textDocument/hover",
        {"textDocument": {"uri": uri}, "position": {"line": 2, "character": 8}},
    )
    assert hover_builtin is not None
    assert "linearly spaced" in hover_builtin["contents"]["value"].lower()

    # Hover user workspace function `helper_compute`
    hover_user = client.request(
        "textDocument/hover",
        {"textDocument": {"uri": uri}, "position": {"line": 1, "character": 12}},
    )
    assert hover_user is not None
    assert "Compute scaled energy" in hover_user["contents"]["value"]

    # Hover local variable `res`
    hover_var = client.request(
        "textDocument/hover",
        {"textDocument": {"uri": uri}, "position": {"line": 2, "character": 20}},
    )
    assert hover_var is not None
    assert "local" in hover_var["contents"]["value"]


def test_document_and_workspace_symbols(lsp: tuple[LspClient, Path]) -> None:
    client, tmp_path = lsp
    doc_uri = (tmp_path / "SignalModel.m").as_uri()
    text = (tmp_path / "SignalModel.m").read_text(encoding="utf-8")
    client.notify(
        "textDocument/didOpen",
        {
            "textDocument": {
                "uri": doc_uri,
                "languageId": "octave",
                "version": 1,
                "text": text,
            }
        },
    )

    doc_syms = client.request("textDocument/documentSymbol", {"textDocument": {"uri": doc_uri}})
    assert len(doc_syms) == 1
    cls_sym = doc_syms[0]
    assert cls_sym["name"] == "SignalModel"
    child_names = {c["name"] for c in cls_sym["children"]}
    assert {"gain", "label", "SignalModel", "apply"}.issubset(child_names)

    ws_syms = client.request("workspace/symbol", {"query": "helper"})
    assert any(s["name"] == "helper_compute" for s in ws_syms)
