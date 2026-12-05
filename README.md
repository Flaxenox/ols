# GNU Octave Language Server (`ols`)

A full-featured **GNU Octave Language Server (LSP)**, **Runtime Runner**, **Debug Adapter (DAP)**, and **Zed Editor Extension**, written in Python 3 (`pygls` + `lsprotocol`) and Rust (`zed_extension_api`), backed directly by the GNU Octave CLI — with **zero dependency on MATLAB or Node.js**.

---

## Table of Contents

1. [Overview & Architecture](#overview--architecture)
2. [Requirements & Dependencies](#requirements--dependencies)
3. [Installation & Setup (Ubuntu)](#installation--setup-ubuntu)
4. [Zed Configuration](#zed-configuration)
5. [Features](#features)
6. [Configuration Options](#configuration-options)
7. [Running & Interactive Sessions](#running--interactive-sessions)
8. [Debugging (DAP)](#debugging-dap)
9. [Troubleshooting](#troubleshooting)
10. [Known Limitations](#known-limitations)
11. [Development & Testing](#development--testing)
12. [Compatibility Matrix](#compatibility-matrix)

---

## Overview & Architecture

`ols` uses a **hybrid dual-engine architecture** so editor intelligence stays fast, non-blocking, and safe while relying on GNU Octave itself as the source of truth:

```text
Zed Editor
  ├── zed-octave (Rust -> wasm32-wasip2)
  │     ├── Tree-sitter highlighting / indents / outline (tree-sitter-matlab)
  │     ├── Launches octave-lsp over STDIO
  │     └── Launches octave-dap over STDIO
  │
  ├── octave-lsp (Python 3 + pygls + lsprotocol)
  │     ├── parser.py / workspace.py   -> Pure-Python Octave lexer, AST & incremental indexer
  │     ├── octave.py / introspection.py -> Serialized persistent octave-cli worker & cache
  │     ├── completion.py / hover.py   -> Completion, signature help, Texinfo docs, hover
  │     ├── diagnostics.py             -> Non-executing __parse_file__ + static lints
  │     ├── navigation.py / symbols.py -> Definition, references, highlights, rename, symbols
  │     ├── formatting.py / folding.py / semantic_tokens.py / actions.py
  │     └── runner.py                  -> Isolated OctaveRunner (CodeLens + executeCommand)
  │
  ├── octave-run (CLI runner & REPL launcher for Zed Tasks)
  └── octave-dap (Python DAP server driving octave-cli PTY debugger)
```

Key design invariants:
- **Zero arbitrary script execution for diagnostics:** Syntax validation uses Octave's `__parse_file__` on non-`classdef` buffers and pure-Python static checking on `classdef` files (because Octave evaluates `classdef` property defaults during `__parse_file__`).
- **Process isolation:** The static LSP introspection worker (`OctaveClient`), the runtime execution session (`OctaveRunner`), and the debugger PTY (`OctaveDapServer`) run in separate subprocesses.
- **No shell injection:** All subprocesses launch via `exec` argument lists, and dynamic strings/paths are encoded via UTF-8 byte arrays (`native2unicode(uint8([...]), 'UTF-8')`).

---

## Requirements & Dependencies

### Runtime Requirements
- **Linux / Ubuntu** (tested on Ubuntu with Wayland/X11)
- **GNU Octave** (`>= 6.0`; developed and verified against **GNU Octave 11.3.0**)
- **Python** (`>= 3.11`; verified on **Python 3.14.8**)
- **Zed Editor** (verified on **Zed 1.31.0**)

### Python Dependencies (`pyproject.toml`)
- `pygls >= 2.0.0` (verified with `3.0.0`)
- `lsprotocol >= 2025.0.0` (verified with `2025.0.0`)
- Dev/test only: `pytest >= 8.0.0`

### Build Dependencies (for Zed WASM Extension)
- **Rust toolchain** (`rustc` / `cargo`) with the `wasm32-wasip2` target (`rustup target add wasm32-wasip2`)

---

## Installation & Setup (Ubuntu)

### 1. Install GNU Octave and Python

```bash
sudo apt update
sudo apt install -y octave python3 python3-venv curl
```

*(If your Ubuntu Python installation lacks `ensurepip`, install [`uv`](https://docs.astral.sh/uv/) in user space instead of system `pip`:)*

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 2. Clone the Repository and Install `octave-lsp`

```bash
git clone https://github.com/Flaxenox/ols.git
cd ols

# Create virtual environment and install dependencies
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

*(Or with standard `venv` + `pip`:)*
```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Expose the CLI entry points on your `PATH` (e.g. `~/.local/bin`):

```bash
mkdir -p ~/.local/bin
ln -sf "$(pwd)/.venv/bin/octave-lsp" ~/.local/bin/octave-lsp
ln -sf "$(pwd)/.venv/bin/octave-run" ~/.local/bin/octave-run
ln -sf "$(pwd)/.venv/bin/octave-dap" ~/.local/bin/octave-dap
```

Verify the installation:

```bash
octave-lsp --version
octave-cli --version
```

### 3. Build and Install the Zed Extension (`zed-octave`)

Install Rust in user space (if not already installed):

```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable --target wasm32-wasip2
source "$HOME/.cargo/env"
```

Build and install the extension into `~/.local/share/zed/extensions/installed/octave`:

```bash
cd zed-octave
cargo build --release --target wasm32-wasip2
cd ..
.venv/bin/python scripts/install_zed_extension.py
```

Or run the bundled helper script `./scripts/install.sh` to perform venv setup, symlinks, WASM build, and Zed extension installation automatically.

---

## Zed Configuration

### Associating `.m` Files with GNU Octave

If you previously installed Zed's `matlab` extension, configure `~/.config/zed/settings.json` so `.m` files open as `Octave` instead of `MATLAB`:

```json
{
  "auto_install_extensions": {
    "matlab": false
  },
  "file_types": {
    "Octave": ["m"]
  },
  "languages": {
    "MATLAB": {
      "enable_language_server": false
    }
  }
}
```

### Installing Zed Tasks (Run File, Run Selection, Interactive REPL)

Copy the provided task definitions to `~/.config/zed/tasks.json` (or `.zed/tasks.json` inside a project):

```bash
cp zed-octave/tasks.json ~/.config/zed/tasks.json
```

Restart Zed (or reload extensions) after installing `zed-octave`.

---

## Features

- **Intelligent Completion (`textDocument/completion`, `completionItem/resolve`):**
  - Built-in and load-path Octave functions via `__builtins__()`, `__list_functions__()`, and `completion_matches()`.
  - Local variables, parameters, return values, loop/catch variables, `global`/`persistent` declarations.
  - Workspace user functions and `classdef` classes.
  - Struct field (`s.field`) and class property/method (`obj.prop`, `obj.method`) completion.
  - File/directory path completion inside file-oriented calls (`load`, `run`, `csvread`, `fopen`, `addpath`, `cd`, etc.).
  - Octave control-flow snippets (`function`, `for`, `if`, `ifelse`, `while`, `switch`, `try`, `unwind_protect`, `classdef`).
- **Documentation & Signatures (`hover`, `signatureHelp`):**
  - Converts Octave Texinfo (`get_help_text`) `@deftypefn`/`@deftypefnx` blocks into Markdown hover popups and multi-overload signature help.
  - Extracts doc comments and signatures for user-defined `.m` functions and classes.
- **Diagnostics (`publishDiagnostics`):**
  - Real-time Octave `__parse_file__` syntax error detection (without executing user scripts).
  - Static structural checks (unclosed delimiters, mismatched `if`/`endif`/`for`/`endfor` blocks, malformed function headers).
  - Conservative semantic/lint checks: `undefined-function` and `undefined-variable` (pure functions only; dynamic scripts and `load`/`eval` scopes are respected without false positives), `assignment-in-condition`, `unused-variable`, `unused-parameter`, `unreachable-code`, `function-name-mismatch`, and configurable `missing-semicolon` hints.
- **Code Navigation & Refactoring:**
  - Go to definition (cross-file, local/nested functions, variables, class members, struct fields, and Octave stdlib `.m` files via `__which__`).
  - Scope-isolated Find References (`includeDeclaration` support) and Read/Write Document Highlights.
  - Scope-safe cross-file Rename (`prepareRename` + `rename`).
  - Hierarchical `documentSymbol` and `workspace/symbol`.
- **Advanced Editing:**
  - Idempotent document and range formatting (`formatting`, `rangeFormatting`) preserving strings, comments, command syntax, unary signs, and `[1 -2]` matrix boundaries.
  - Full semantic tokens (`semanticTokens/full`).
  - Folding ranges (`foldingRange`) for comments, functions, classes, control flow, and multiline matrices.
  - Diagnostic QuickFixes and Refactoring CodeActions (`codeAction`).

---

## Configuration Options

Configure in `~/.config/zed/settings.json` under `lsp.octave-lsp`:

```json
{
  "lsp": {
    "octave-lsp": {
      "initialization_options": {
        "octavePath": "octave-cli",
        "requestTimeout": 10.0,
        "diagnosticsEnabled": true,
        "diagnosticsDebounceMs": 180,
        "lintMissingSemicolon": true,
        "lintUnusedVariables": true,
        "lintUndefinedSymbols": true,
        "indentSize": 2,
        "insertSpaces": true,
        "logLevel": "INFO"
      }
    }
  }
}
```

Environment variables (`OCTAVE_LSP_OCTAVE_PATH`, `OCTAVE_LSP_LOG_LEVEL`, `OCTAVE_LSP_TIMEOUT`) are also supported.

---

## Running & Interactive Sessions

1. **CodeLens:** Click `▶ Run Octave File` above scripts or zero-argument functions to execute via `octave.runFile` in the persistent LSP `OctaveRunner` session.
2. **LSP Commands (`workspace/executeCommand`):**
   - `octave.runFile` (`[uri]`)
   - `octave.runSelection` (`[uri, code]`)
   - `octave.evalCommand` (`[code]`)
   - `octave.cancelExecution`
   - `octave.resetSession`
3. **Zed Tasks (`zed-octave/tasks.json`):**
   - **Octave: Run Current File** — executes `$ZED_FILE` with `octave-run file`, printing stdout/stderr and clickable `file:line:column` stack traces in Zed's terminal panel.
   - **Octave: Run Selected Code** — executes `$ZED_SELECTED_TEXT`.
   - **Octave: Interactive REPL** — launches an interactive GNU Octave CLI session in Zed's terminal.

---

## Debugging (DAP)

`zed-octave` registers the `octave` debug adapter backed by `octave-dap` (`octave_lsp/debugger.py`).

Example `.zed/debug.json`:

```json
[
  {
    "label": "Debug current Octave file",
    "adapter": "octave",
    "request": "launch",
    "program": "$ZED_FILE",
    "cwd": "$ZED_DIRNAME",
    "stopOnEntry": false
  }
]
```

Supported inside Zed Debugger:
- Line breakpoints (scripts, main functions, and subfunctions) and conditional breakpoints
- Step over (`dbstep`), step into (`dbstep in`), step out (`dbstep out`), continue (`dbcont`), pause (`SIGINT`)
- Call stack (`dbstack`) with frame switching (`dbup`/`dbdown`)
- Locals, Globals, struct field expansion, expression evaluation (`evaluate`), and variable mutation (`setVariable`)

---

## Troubleshooting

- **`.m` files open as MATLAB or Objective-C:** Ensure `"file_types": { "Octave": ["m"] }` is set in `~/.config/zed/settings.json`.
- **`octave-lsp` not found by Zed:** Verify `which octave-lsp`, `which octave-run`, and `which octave-dap` resolve in your login shell `PATH` (e.g. `~/.local/bin`), or set `lsp.octave-lsp.binary.path` in `settings.json`.
- **GNU Octave missing warning:** Install `octave` (`sudo apt install octave`) or set `initialization_options.octavePath` to the full path of `octave-cli`.
- **Inspecting LSP logs:** In Zed, run `dev: open language server logs` from the command palette, or inspect `~/.local/share/zed/logs/Zed.log`. All `octave-lsp` logs go strictly to `stderr`.

---

## Known Limitations

See [COMPATIBILITY.md](COMPATIBILITY.md) for the full feature-by-feature breakdown:
- **DAP `attach` is unsupported:** GNU Octave CLI cannot attach to an external running Octave process.
- **`classdef` static diagnostics only:** Octave's `__parse_file__` evaluates `classdef` property default expressions, so `classdef` files are checked by the zero-execution Python parser rather than `__parse_file__`.
- **Single-threaded debugging & no reverse stepping:** Octave executes in a single thread without reverse execution, data breakpoints, or function-name breakpoints.
- **Built-in `nargin`/`nargout`:** Octave does not expose `nargin` for compiled C++ built-ins; signatures are extracted from Texinfo `@deftypefn` help blocks instead.

---

## Development & Testing

```bash
# Run the full automated test suite (Milestones 1–7)
.venv/bin/pytest -v

# Check Rust/WASM Zed extension compilation
cd zed-octave && cargo check --target wasm32-wasip2
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for development guidelines and architecture notes.

---

## Compatibility Matrix

See [COMPATIBILITY.md](COMPATIBILITY.md).
