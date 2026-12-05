"""Milestone 7 tests for scale, concurrency, crash recovery, edge cases, and conditional DAP."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from octave_lsp.octave import OctaveClient, OctaveTimeoutError
from octave_lsp.workspace import WorkspaceIndex
from tests.test_milestone6_runtime_debug import DAP_BIN, LSP_BIN, JsonRpcClient


def test_octave_client_crash_and_timeout_recovery() -> None:
    """Persistent Octave worker must recover transparently from crashes and timeouts."""

    async def _run() -> None:
        client = OctaveClient(request_timeout=0.5)
        await client.start()
        assert client.is_running

        # 1. Simulate unexpected worker crash (SIGKILL)
        assert client._process is not None
        client._process.kill()
        await client._process.wait()
        assert not client.is_running

        # evaluate() must automatically restart and succeed
        out = await client.evaluate("printf('ALIVE:%d', 99);")
        assert out.strip() == "ALIVE:99"
        assert client.is_running

        # 2. Simulate timeout and verify subsequent call succeeds cleanly
        try:
            await client.evaluate("pause(2.0);", timeout=0.3)
            raise AssertionError("Expected OctaveTimeoutError")
        except OctaveTimeoutError:
            pass

        out2 = await client.evaluate("printf('AFTER_TO:%d', 7);")
        assert out2.strip() == "AFTER_TO:7"
        await client.stop()

    asyncio.run(_run())


def test_large_workspace_incremental_indexing_and_large_file(tmp_path: Path) -> None:
    """Verify fast incremental indexing on 150 files and full LSP intelligence on a 1500-line file."""
    for i in range(150):
        (tmp_path / f"ws_mod_{i:03d}.m").write_text(
            f"function y = ws_mod_{i:03d}(x)\n  y = x + {i};\nendfunction\n",
            encoding="utf-8",
        )

    ws = WorkspaceIndex()
    ws.set_roots([tmp_path.as_uri()])
    t0 = time.perf_counter()
    count1 = ws.index_workspace()
    elapsed1 = time.perf_counter() - t0
    assert count1 == 150
    assert elapsed1 < 3.0

    # Re-indexing without changes skips untouched files
    t1 = time.perf_counter()
    count2 = ws.index_workspace()
    elapsed2 = time.perf_counter() - t1
    assert count2 == 0
    assert elapsed2 < 0.5

    # Large 1,500-line Octave file over live LSP
    big_lines = ["function acc = big_octave_script(seed)"]
    for i in range(500):
        big_lines.append(f"  v_{i} = sin(seed + {i});")
        big_lines.append(f"  if (v_{i} > 0)")
        big_lines.append(f"    acc = v_{i};")
        big_lines.append("  endif")
    big_lines.append("  acc = ws_mod_149(acc);")
    big_lines.append("endfunction")
    big_src = "\n".join(big_lines) + "\n"
    big_uri = (tmp_path / "big_octave_script.m").as_uri()

    client = JsonRpcClient([LSP_BIN, "--stdio", "--log-level", "WARNING"])
    try:
        client.lsp_request(
            "initialize",
            {
                "processId": None,
                "rootUri": tmp_path.as_uri(),
                "workspaceFolders": [{"uri": tmp_path.as_uri(), "name": tmp_path.name}],
                "capabilities": {},
            },
        )
        client.lsp_notify("initialized", {})
        client.lsp_notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": big_uri,
                    "languageId": "octave",
                    "version": 1,
                    "text": big_src,
                }
            },
        )

        # Burst concurrent-style requests back-to-back
        sem = client.lsp_request("textDocument/semanticTokens/full", {"textDocument": {"uri": big_uri}})
        assert len(sem["data"]) > 100

        folds = client.lsp_request("textDocument/foldingRange", {"textDocument": {"uri": big_uri}})
        assert len(folds) >= 500

        defn = client.lsp_request(
            "textDocument/definition",
            {"textDocument": {"uri": big_uri}, "position": {"line": len(big_lines) - 2, "character": 10}},
        )
        assert defn is not None
        assert defn["uri"] == (tmp_path / "ws_mod_149.m").as_uri()

        ws_syms = client.lsp_request("workspace/symbol", {"query": "ws_mod_149"})
        assert any(s["name"] == "ws_mod_149" for s in ws_syms)

        client.lsp_request("shutdown", None)
        client.lsp_notify("exit", None)
    finally:
        client.close()


def test_octave_edge_cases_empty_unicode_transpose_and_unwind(tmp_path: Path) -> None:
    """Test empty buffers, UTF-8 text, matrix transpose vs strings, and Octave blocks."""
    client = JsonRpcClient([LSP_BIN, "--stdio", "--log-level", "WARNING"])
    try:
        client.lsp_request(
            "initialize",
            {"processId": None, "rootUri": tmp_path.as_uri(), "capabilities": {}},
        )
        client.lsp_notify("initialized", {})

        # 1. Empty file
        empty_uri = (tmp_path / "empty.m").as_uri()
        client.lsp_notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": empty_uri, "languageId": "octave", "version": 1, "text": ""}},
        )
        assert client.lsp_request("textDocument/documentSymbol", {"textDocument": {"uri": empty_uri}}) == []
        assert client.lsp_request("textDocument/foldingRange", {"textDocument": {"uri": empty_uri}}) == []
        assert (
            client.lsp_request(
                "textDocument/formatting",
                {"textDocument": {"uri": empty_uri}, "options": {"tabSize": 2, "insertSpaces": True}},
            )
            == []
        )

        # 2. Octave-specific syntax: unwind_protect, do..until, transpose ', Unicode strings, #{...#}
        edge_uri = (tmp_path / "octave_idioms.m").as_uri()
        edge_src = (
            "#{\n"
            "  Unicode block comment: αβγ 🚀\n"
            "#}\n"
            "function out = octave_idioms(A, B)\n"
            "  msg = \"café\";\n"
            "  k = 0;\n"
            "  do\n"
            "    k++;\n"
            "  until (k >= 2)\n"
            "  unwind_protect\n"
            "    out = (A' * B') + length(msg) + k;\n"
            "  unwind_protect_cleanup\n"
            "    disp('cleanup');\n"
            "  end_unwind_protect\n"
            "endfunction\n"
        )
        client.lsp_notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": edge_uri, "languageId": "octave", "version": 1, "text": edge_src}},
        )

        # Wait for diagnostics -> expect zero syntax or false semantic errors
        deadline = time.monotonic() + 5.0
        diags = None
        while time.monotonic() < deadline:
            msg = client.read_message()
            if msg.get("method") == "textDocument/publishDiagnostics" and msg["params"]["uri"] == edge_uri:
                diags = msg["params"]["diagnostics"]
                break
        assert diags is not None
        assert not any(d["severity"] == 1 for d in diags), f"Unexpected errors: {diags}"
        assert not any(d.get("code") == "undefined-variable" for d in diags)

        # Formatting preserves idioms cleanly and is idempotent
        fmt_edits = client.lsp_request(
            "textDocument/formatting",
            {"textDocument": {"uri": edge_uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        assert fmt_edits == []

        client.lsp_request("shutdown", None)
        client.lsp_notify("exit", None)
    finally:
        client.close()


def test_dap_conditional_breakpoint_and_missing_program_error(tmp_path: Path) -> None:
    """Verify conditional breakpoints stop only when condition holds and missing files fail cleanly."""
    prog = tmp_path / "cond_loop.m"
    prog.write_text(
        "function acc = cond_loop()\n"
        "  acc = 0;\n"
        "  for i = 1:5\n"
        "    acc = acc + i;\n"
        "  endfor\n"
        "endfunction\n",
        encoding="utf-8",
    )

    dap = JsonRpcClient([DAP_BIN, "--stdio"])
    try:
        dap.dap_request("initialize", {"adapterID": "octave"})
        dap.wait_dap_event("initialized")

        # Missing file must fail gracefully without crashing DAP server
        seq = dap._next_id
        dap._next_id += 1
        dap.send(
            {
                "seq": seq,
                "type": "request",
                "command": "launch",
                "arguments": {"request": "launch", "program": str(tmp_path / "missing.m")},
            }
        )
        while True:
            resp = dap.read_message()
            if resp.get("type") == "response" and resp.get("request_seq") == seq:
                assert resp["success"] is False
                assert "not found" in resp["message"].lower()
                break

        # Valid launch with conditional breakpoint `i == 4`
        dap.dap_request("launch", {"request": "launch", "program": str(prog), "cwd": str(tmp_path)})
        bp_res = dap.dap_request(
            "setBreakpoints",
            {
                "source": {"path": str(prog)},
                "breakpoints": [{"line": 4, "condition": "i == 4"}],
            },
        )
        assert bp_res["breakpoints"][0]["verified"] is True

        dap.dap_request("configurationDone")
        dap.wait_dap_event("stopped")

        ev = dap.dap_request("evaluate", {"expression": "i", "frameId": 0})
        assert ev["result"].strip() == "4"

        dap.dap_request("continue", {"threadId": 1})
        dap.wait_dap_event("terminated")
        dap.dap_request("disconnect")
    finally:
        dap.close()
