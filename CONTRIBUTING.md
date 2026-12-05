# Contributing to `ols`

Thank you for contributing to **ols** (GNU Octave Language Server for Zed)!

## Development Setup

1. Ensure GNU Octave (`octave-cli`), Python `>= 3.11`, and Rust (`wasm32-wasip2` target) are installed.
2. Create a virtual environment and install editable dependencies:
   ```bash
   uv venv .venv
   uv pip install --python .venv/bin/python -e ".[dev]"
   ```
3. Build the Zed extension:
   ```bash
   cd zed-octave
   cargo build --release --target wasm32-wasip2
   ```

## Running Tests

All tests run against the real `octave-cli`, `octave-lsp`, `octave-run`, and `octave-dap` binaries:

```bash
.venv/bin/pytest -v
```

For Rust/WASM compilation checks:

```bash
cd zed-octave && cargo check --target wasm32-wasip2
```

## Guidelines

- Keep `stdout` strictly reserved for JSON-RPC framing in `octave-lsp` and `octave-dap`; log only to `stderr`.
- Never execute arbitrary user code in diagnostics, hover, completion, or indexing paths.
- Never construct shell commands from user-controlled strings; pass arguments via `exec` arrays and encode Octave strings with `encode_octave_utf8_expr`.
- Add integration tests for every new LSP/DAP behavior or bug fix.
