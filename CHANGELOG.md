# Changelog

All notable changes to **`ols` (GNU Octave Language Server for Zed)** are documented in this file.

## [0.1.0] - 2026-12-06

### Added
- **LSP Foundation (`octave-lsp`):** `pygls` v3 + `lsprotocol` 2025 STDIO server with persistent, serialized `OctaveClient` worker, crash/timeout recovery, and graceful missing-Octave diagnostics.
- **Completion & Documentation:** Built-in and load-path function completion (`__builtins__`, `__list_functions__`, `completion_matches`), workspace/local user functions, variables, struct fields, `classdef` members, file-path completion, Octave snippets, lazy `completionItem/resolve`, Texinfo `@deftypefn` signature help, Markdown hover docs, `documentSymbol`, and `workspace/symbol`.
- **Diagnostics:** Non-executing Octave `__parse_file__` syntax checks (with zero-execution `classdef` static guard), structural block/delimiter checks, and dynamic-workspace-safe static analysis (`undefined-function`, `undefined-variable`, `assignment-in-condition`, `unused-variable`, `unused-parameter`, `unreachable-code`, `function-name-mismatch`, `missing-semicolon`).
- **Navigation:** Cross-file `definition` (including stdlib `.m` resolution via `__which__`), scope-isolated `references`, Read/Write `documentHighlight`, and cross-file `prepareRename` / `rename`.
- **Advanced Editor Features:** Configurable, idempotent `formatting` and `rangeFormatting`, `semanticTokens/full`, `foldingRange`, and diagnostic-driven QuickFix & Refactor `codeAction`s.
- **Runtime & Debugging:** Isolated persistent `OctaveRunner` with `workspace/executeCommand`, `CodeLens`, `octave-run` CLI (`file`, `selection`, interactive `repl`), clickable `file:line:column` stack traces, and `octave-dap` Debug Adapter Protocol server driving `octave-cli` PTY debugging.
- **Zed Extension (`zed-octave`):** Rust WASM (`wasm32-wasip2`) extension registering `Octave` for `.m` files, custom completion/symbol labels, DAP adapter configuration (`debug_adapter_schemas/octave.json`), and Zed tasks (`zed-octave/tasks.json`).
