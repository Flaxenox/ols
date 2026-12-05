"""Install the compiled zed-octave extension into a Zed data directory."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ZED_EXT_SRC = PROJECT_ROOT / "zed-octave"
WASM_SRC = ZED_EXT_SRC / "target" / "wasm32-wasip2" / "release" / "zed_octave.wasm"


def install_extension(zed_data_dir: Path, matlab_grammar_wasm: Path | None = None) -> Path:
    """Install zed-octave into <zed_data_dir>/extensions/installed/octave."""
    if not WASM_SRC.is_file():
        raise FileNotFoundError(
            f"Compiled extension WASM not found at {WASM_SRC}. "
            "Run 'cargo build --release --target wasm32-wasip2' in zed-octave/."
        )

    ext_root = zed_data_dir / "extensions"
    installed_dir = ext_root / "installed"
    dest_dir = installed_dir / "octave"
    dest_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(ZED_EXT_SRC / "extension.toml", dest_dir / "extension.toml")
    shutil.copy2(WASM_SRC, dest_dir / "extension.wasm")

    langs_dest = dest_dir / "languages" / "octave"
    if langs_dest.exists():
        shutil.rmtree(langs_dest)
    shutil.copytree(ZED_EXT_SRC / "languages" / "octave", langs_dest)

    schemas_src = ZED_EXT_SRC / "debug_adapter_schemas"
    if schemas_src.is_dir():
        schemas_dest = dest_dir / "debug_adapter_schemas"
        if schemas_dest.exists():
            shutil.rmtree(schemas_dest)
        shutil.copytree(schemas_src, schemas_dest)

    # Copy prebuilt tree-sitter-matlab grammar if available (e.g. from existing matlab ext).
    grammar_src = matlab_grammar_wasm
    if grammar_src is None:
        default_matlab_wasm = (
            Path.home()
            / ".local"
            / "share"
            / "zed"
            / "extensions"
            / "installed"
            / "matlab"
            / "grammars"
            / "matlab.wasm"
        )
        if default_matlab_wasm.is_file():
            grammar_src = default_matlab_wasm

    if grammar_src is not None and grammar_src.is_file():
        grammars_dest = dest_dir / "grammars"
        grammars_dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(grammar_src, grammars_dest / "matlab.wasm")

    index_path = ext_root / "index.json"
    if index_path.is_file():
        index_data = json.loads(index_path.read_text(encoding="utf-8"))
    else:
        index_data = {
            "extensions": {},
            "themes": {},
            "icon_themes": {},
            "languages": {},
        }

    index_data.setdefault("extensions", {})["octave"] = {
        "manifest": {
            "id": "octave",
            "name": "GNU Octave",
            "version": "0.1.0",
            "schema_version": 1,
            "description": "Full GNU Octave IDE support for Zed (LSP and DAP backed by GNU Octave CLI).",
            "repository": "https://github.com/Flaxenox/ols",
            "authors": ["Flaxenox"],
            "lib": {"kind": "Rust", "version": "0.7.0"},
            "themes": [],
            "icon_themes": [],
            "languages": ["languages/octave"],
            "grammars": {
                "matlab": {
                    "repository": "https://github.com/acristoffers/tree-sitter-matlab",
                    "rev": "574dde565caddf8cf44eec7df3cb89eb96053ed7",
                    "path": None,
                }
            },
            "language_servers": {
                "octave-lsp": {
                    "language": None,
                    "languages": ["Octave"],
                    "language_ids": {},
                    "code_action_kinds": None,
                }
            },
            "debug_adapters": {
                "octave": {
                    "schema_path": "debug_adapter_schemas/octave.json",
                }
            },
            "context_servers": {},
            "slash_commands": {},
            "snippets": None,
            "capabilities": [],
        },
        "dev": True,
    }

    index_data.setdefault("languages", {})["Octave"] = {
        "extension": "octave",
        "path": "languages/octave",
        "matcher": {
            "path_suffixes": ["m"],
            "first_line_pattern": None,
            "modeline_aliases": [],
        },
        "hidden": False,
        "grammar": "matlab",
        "query_files": 47,
    }

    index_path.write_text(json.dumps(index_data, indent=2) + "\n", encoding="utf-8")
    return dest_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Install zed-octave into Zed data dir.")
    parser.add_argument(
        "--zed-data-dir",
        type=Path,
        default=Path.home() / ".local" / "share" / "zed",
        help="Zed data directory (default: ~/.local/share/zed).",
    )
    args = parser.parse_args()
    dest = install_extension(args.zed_data_dir)
    print(f"Installed zed-octave to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
