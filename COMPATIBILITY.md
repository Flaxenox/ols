# Feature Compatibility Matrix

Comparison of **`ols` (GNU Octave Language Server for Zed)** against the official [MathWorks MATLAB Language Server](https://github.com/mathworks/MATLAB-language-server), documenting verified capabilities, GNU Octave version support, Zed integration status, and honest technical limitations.

**Verified environment:** GNU Octave `11.3.0`, Python `3.14.8`, `pygls` `3.0.0`, `lsprotocol` `2025.0.0`, Zed `1.31.0` (`zed_extension_api` `0.7.0`).
**Minimum supported GNU Octave:** `6.x+` (relies on `__builtins__`, `__list_functions__`, `__keywords__`, `__which__`, `__parse_file__`, `get_help_text`, `completion_matches`, `evalc`, `dbstop`/`dbstack`/`dbstep`).

---

## 1. LSP Capabilities & Editor Intelligence

| Feature / LSP Capability | MathWorks MATLAB LS | `ols` (GNU Octave LS) | Zed Integration | Verification & Notes |
| --- | --- | --- | --- | --- |
| Built-in function completion | Yes (MATLAB) | Yes | Verified | Uses Octave `__builtins__()`, `__list_functions__()`, and `completion_matches()` with session caching |
| User function & workspace completion | Yes | Yes | Verified | Incremental workspace `.m` indexing + open unsaved buffers |
| Variable & parameter completion | Yes | Yes | Verified | Scope-aware local, param, return, loop, catch, global, persistent vars |
| Struct & class member completion | Yes | Yes | Verified | Tracks `s.field` writes, workspace `classdef` members, and Octave `properties()`/`methods()` |
| File & directory path completion | Partial | Yes | Verified | Relative/absolute path completion inside file-API strings and commands |
| Snippet completion | Yes (R2025a+) | Yes | Verified | Octave-idiomatic snippets (`endfunction`, `endif`, `endfor`, `unwind_protect`, etc.) |
| Completion documentation (`completionItem/resolve`) | Yes | Yes | Verified | Lazy Texinfo-to-Markdown doc & signature resolution |
| Function signature help (`signatureHelpProvider`) | Yes | Yes | Verified | Multi-overload Texinfo `@deftypefn`/`@deftypefnx` + user function headers |
| Hover documentation (`hoverProvider`) | Yes | Yes | Verified | Built-in/stdlib Texinfo Markdown + `__which__` path + user doc comments + variable info |
| Document symbols (`documentSymbolProvider`) | Yes | Yes | Verified | Hierarchical classes, properties, methods, functions, nested functions, variables |
| Workspace symbols (`workspaceSymbolProvider`) | Yes | Yes | Verified | Incremental workspace-wide symbol search |
| Syntax diagnostics (`publishDiagnostics`) | Yes | Yes | Verified | Octave `__parse_file__` (non-executing) + static structural checks |
| Static lint & undefined symbol diagnostics | Yes (Code Analyzer) | Yes | Verified | Conservative scope checks; respects dynamic scripts and `load`/`eval` |
| Go to definition (`definitionProvider`) | Yes | Yes | Verified | Cross-file functions, nested/subfunctions, locals, class members, struct fields, stdlib `.m` via `__which__` |
| Find references (`referencesProvider`) | Yes | Yes | Verified | Cross-file and lexically isolated references (`includeDeclaration` honored) |
| Document highlights (`documentHighlightProvider`) | Yes | Yes | Verified | Distinguishes `Read` vs `Write` highlights within scope |
| Symbol rename (`renameProvider` + `prepareRename`) | Yes | Yes | Verified | Scope-safe cross-file `WorkspaceEdit` updates; rejects keywords/built-ins |
| Quick fixes & refactoring (`codeActionProvider`) | Yes | Yes | Verified | Fixes for missing `;`, `=` in condition, name mismatch, unused vars/params, unreachable code, typo suggestions; `end` conversion & doc template |
| Document formatting (`documentFormattingProvider`) | Yes | Yes | Verified | Configurable indent; preserves strings, comments, commands, unary `-x`, matrix `[1 -2]`; idempotent |
| Range formatting (`documentRangeFormattingProvider`) | Yes | Yes | Verified | Indents selected lines in surrounding block/bracket context |
| Semantic tokens (`semanticTokensProvider`) | Yes | Yes | Verified | Classifies keywords, functions (`defaultLibrary`), methods, classes, params, variables, properties, comments, strings, numbers, operators |
| Code folding (`foldingRangeProvider`) | Yes | Yes | Verified | Multiline comments, functions, classes, control-flow blocks, multiline `[...]`/`{...}` |
| CodeLens (`codeLensProvider`) | No | Yes | Verified | `▶ Run Octave File` on scripts and 0-arg entry functions |

---

## 2. Runtime Execution & Debugging (DAP)

| Feature | MathWorks MATLAB LS | `ols` (`octave-lsp` / `octave-run` / `octave-dap`) | Zed Integration | Notes & Limitations |
| --- | --- | --- | --- | --- |
| Run current `.m` file | Yes | Yes | Verified | `octave.runFile` command, CodeLens, and `octave-run file` Zed task |
| Run selected code | Yes | Yes | Verified | `octave.runSelection` and `octave-run selection` |
| Persistent session state | Yes | Yes | Verified | `OctaveRunner` retains variables across selection/eval runs until `octave.resetSession` |
| Interactive Octave REPL | Via MATLAB | Yes (`octave-run repl`) | Verified (PTY + Zed Task) | Launches interactive `octave-cli` in Zed terminal |
| Output & clickable error stack traces | Yes | Yes | Verified | Captures separated stdout/stderr and parses `file:line:column` frames |
| Execution timeout & cancellation | Yes | Yes | Verified | `SIGINT` cancellation + timeout process kill & clean worker restart |
| Launch debugging (`launch`) | Yes | Yes (`octave-dap`) | Verified (DAP + Extension) | Drives `octave-cli` PTY debugger (`dbstop`, `dbstep`, `dbcont`, `dbstack`) |
| Attach debugging (`attach`) | Partial | **Unsupported** | Explicitly rejected | GNU Octave CLI debugger cannot attach to an external running PID |
| Line & conditional breakpoints | Yes | Yes | Verified | Main functions, subfunctions (`file>subfcn`), scripts, and `if 'cond'` conditions |
| Step over / step into / step out / continue | Yes | Yes | Verified | Mapped to `dbstep`, `dbstep in`, `dbstep out`, `dbcont` |
| Call stack & local/global/struct inspection | Yes | Yes | Verified | Uses `dbstack`, `who`, `evalc('disp(...)')`, `fieldnames`, `dbup`/`dbdown` |
| Variable mutation & hover evaluate | Yes | Yes | Verified | DAP `evaluate` and `setVariable` in paused debug frame |
| Reverse stepping / data / function breakpoints | No | **Unsupported** | Advertised `false` | Not provided by GNU Octave's CLI debugger |

---

## 3. GNU Octave Specifics & Honest Limitations

1. **`classdef` static-only diagnostics:** Probing Octave `11.3.0` showed `__parse_file__` evaluates `classdef` property default initializers when constructing class metadata. To uphold the rule against executing user code for diagnostics, `classdef` files bypass `__parse_file__` and are validated by the zero-execution Python parser instead.
2. **Single syntax error per `__parse_file__` pass:** Octave's parser aborts at the first syntax error in a file; additional unclosed delimiters/blocks are reported by the Python structural checker.
3. **Built-in function signatures:** Octave throws `number of input arguments unavailable for built-in function objects` when calling `nargin` on C++ built-ins, so signatures are parsed from Octave's Texinfo `@deftypefn`/`@deftypefnx` documentation.
4. **Breakpoint persistence on external file edits:** Octave natively clears breakpoints if an `.m` file's timestamp appears newer than when it was parsed. `octave-dap` sets `ignore_function_time_stamp('all')` during active debug sessions so freshly saved files keep breakpoints reliably; editing a file mid-session requires restarting debug or re-setting breakpoints.
5. **Tree-sitter grammar reuse:** `zed-octave` reuses `tree-sitter-matlab`, which handles shared syntax and `endfunction`, while some Octave-only syntactic forms (`#{...#}`, `++`, `unwind_protect`) rely on semantic tokens (`semanticTokens/full`) for accurate highlighting.
6. **Octave version verification:** Automated and live Zed integration tests were executed on **GNU Octave 11.3.0**; compatibility with Octave 6.x–10.x is inferred from documented built-in interfaces (`__parse_file__`, `get_help_text`, `completion_matches`, `dbstop`), not directly tested in CI against older Octave binaries.
