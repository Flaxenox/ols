"""Install the compiled zed-octave extension into a Zed data directory."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import urllib.request
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ZED_EXT_SRC = PROJECT_ROOT / "zed-octave"
WASM_SRC = ZED_EXT_SRC / "target" / "wasm32-wasip2" / "release" / "zed_octave.wasm"

WASI_SDK_TAG = "wasi-sdk-25"
WASI_SDK_VERSION = "25.0"

_QUERY_FILE_BITS = {
    "highlights.scm": 1 << 0,
    "brackets.scm": 1 << 1,
    "indents.scm": 1 << 2,
    "outline.scm": 1 << 3,
    "injections.scm": 1 << 4,
    "overrides.scm": 1 << 5,
}


def _default_cache_dir() -> Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
    return base / "ols"


def _read_api_version(cargo_toml_path: Path) -> str:
    data = tomllib.loads(cargo_toml_path.read_text(encoding="utf-8"))
    dep = data.get("dependencies", {}).get("zed_extension_api")
    if isinstance(dep, str):
        return dep
    if isinstance(dep, dict) and isinstance(dep.get("version"), str):
        return dep["version"]
    return "0.7.0"


def _compute_query_mask(lang_dir: Path) -> int:
    mask = 0
    for name, bit in _QUERY_FILE_BITS.items():
        if (lang_dir / name).is_file():
            mask |= bit
    return mask


def _wasi_sdk_archive_name() -> str:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    arch_map = {
        "x86_64": "x86_64",
        "amd64": "x86_64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    os_map = {
        "linux": "linux",
        "darwin": "macos",
    }
    arch = arch_map.get(machine)
    os_part = os_map.get(sys_name)
    if not arch or not os_part:
        raise RuntimeError(
            f"Unsupported platform for automatic wasi-sdk download: {sys_name}/{machine}. "
            "Set WASI_SDK_PATH or pass --matlab-grammar-wasm."
        )
    return f"wasi-sdk-{WASI_SDK_VERSION}-{arch}-{os_part}.tar.gz"


def _find_or_download_wasi_clang(cache_dir: Path, zed_data_dir: Path) -> Path:
    env_sdk = os.environ.get("WASI_SDK_PATH")
    if env_sdk:
        candidate = Path(env_sdk) / "bin" / "clang"
        if candidate.is_file():
            return candidate

    for pattern_root in (cache_dir, zed_data_dir / "extensions" / "work"):
        if pattern_root.is_dir():
            for clang in sorted(pattern_root.glob("**/wasi-sdk*/bin/clang")):
                if clang.is_file():
                    return clang

    archive_name = _wasi_sdk_archive_name()
    url = f"https://github.com/WebAssembly/wasi-sdk/releases/download/{WASI_SDK_TAG}/{archive_name}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive_path = cache_dir / archive_name

    print(f"==> Downloading {archive_name} for tree-sitter grammar compilation")
    with tempfile.NamedTemporaryFile(dir=cache_dir, delete=False, suffix=".tar.gz") as tmp:
        tmp_path = Path(tmp.name)
    try:
        urllib.request.urlretrieve(url, tmp_path)
        tmp_path.replace(archive_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    with tarfile.open(archive_path, "r:gz") as tar:
        tar.extractall(cache_dir, filter="data")

    for clang in sorted(cache_dir.glob("wasi-sdk-*/bin/clang")):
        if clang.is_file():
            return clang

    raise RuntimeError(f"wasi-sdk clang binary not found after extracting {archive_path}")


def _build_grammar_wasm(
    grammar_name: str,
    repo_url: str,
    rev: str,
    cache_dir: Path,
    zed_data_dir: Path,
) -> Path:
    grammars_cache = cache_dir / "grammars"
    grammars_cache.mkdir(parents=True, exist_ok=True)
    cached_wasm = grammars_cache / f"{grammar_name}-{rev}.wasm"
    if cached_wasm.is_file():
        return cached_wasm

    repo_dir = grammars_cache / f"tree-sitter-{grammar_name}"
    if not (repo_dir / ".git").is_dir():
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        subprocess.run(
            ["git", "clone", "--filter=blob:none", repo_url, str(repo_dir)],
            check=True,
        )
    else:
        subprocess.run(
            ["git", "-C", str(repo_dir), "fetch", "--depth=1", "origin", rev],
            check=False,
        )
    subprocess.run(
        ["git", "-C", str(repo_dir), "checkout", "--force", rev],
        check=True,
    )

    src_dir = repo_dir / "src"
    parser_c = src_dir / "parser.c"
    if not parser_c.is_file():
        raise FileNotFoundError(f"Grammar parser.c not found at {parser_c}")

    sources = [str(parser_c)]
    scanner_c = src_dir / "scanner.c"
    if scanner_c.is_file():
        sources.append(str(scanner_c))

    clang = _find_or_download_wasi_clang(cache_dir, zed_data_dir)
    with tempfile.NamedTemporaryFile(dir=grammars_cache, delete=False, suffix=".wasm") as tmp:
        tmp_wasm = Path(tmp.name)
    try:
        subprocess.run(
            [
                str(clang),
                "-fPIC",
                "-shared",
                "-Os",
                "-Wl,--max-memory=4294967296",
                f"-Wl,--export=tree_sitter_{grammar_name}",
                "-I",
                str(src_dir),
                *sources,
                "-o",
                str(tmp_wasm),
            ],
            check=True,
        )
        tmp_wasm.replace(cached_wasm)
    except Exception:
        tmp_wasm.unlink(missing_ok=True)
        raise

    return cached_wasm


def resolve_matlab_grammar(
    zed_data_dir: Path,
    repo_url: str,
    rev: str,
    cache_dir: Path,
    matlab_grammar_wasm: Path | None = None,
) -> Path:
    """Locate an existing matlab.wasm or compile it from tree-sitter-matlab."""
    if matlab_grammar_wasm is not None:
        if not matlab_grammar_wasm.is_file():
            raise FileNotFoundError(f"Specified matlab grammar WASM not found: {matlab_grammar_wasm}")
        return matlab_grammar_wasm

    for candidate in (
        ZED_EXT_SRC / "grammars" / "matlab.wasm",
        zed_data_dir / "extensions" / "installed" / "matlab" / "grammars" / "matlab.wasm",
    ):
        if candidate.is_file():
            return candidate

    return _build_grammar_wasm("matlab", repo_url, rev, cache_dir, zed_data_dir)


def install_extension(
    zed_data_dir: Path,
    matlab_grammar_wasm: Path | None = None,
    cache_dir: Path | None = None,
) -> Path:
    """Install zed-octave into <zed_data_dir>/extensions/installed/octave."""
    if not WASM_SRC.is_file():
        raise FileNotFoundError(
            f"Compiled extension WASM not found at {WASM_SRC}. "
            "Run 'cargo build --release --target wasm32-wasip2' in zed-octave/."
        )

    ext_toml_text = (ZED_EXT_SRC / "extension.toml").read_text(encoding="utf-8")
    ext_manifest: dict[str, Any] = tomllib.loads(ext_toml_text)
    api_version = _read_api_version(ZED_EXT_SRC / "Cargo.toml")

    grammar_cfg = ext_manifest.get("grammars", {}).get("matlab", {})
    grammar_repo = grammar_cfg.get("repository", "https://github.com/acristoffers/tree-sitter-matlab")
    grammar_rev = grammar_cfg.get("rev", "574dde565caddf8cf44eec7df3cb89eb96053ed7")

    resolved_cache = cache_dir if cache_dir is not None else _default_cache_dir()
    grammar_src = resolve_matlab_grammar(
        zed_data_dir=zed_data_dir,
        repo_url=grammar_repo,
        rev=grammar_rev,
        cache_dir=resolved_cache,
        matlab_grammar_wasm=matlab_grammar_wasm,
    )

    ext_root = zed_data_dir / "extensions"
    installed_dir = ext_root / "installed"
    dest_dir = installed_dir / "octave"
    if dest_dir.is_symlink():
        dest_dir.unlink()
    dest_dir.mkdir(parents=True, exist_ok=True)

    installed_toml = ext_toml_text
    if "lib" not in ext_manifest:
        installed_toml = (
            ext_toml_text.rstrip()
            + f'\n\n[lib]\nkind = "Rust"\nversion = "{api_version}"\n'
        )
    (dest_dir / "extension.toml").write_text(installed_toml, encoding="utf-8")
    shutil.copy2(WASM_SRC, dest_dir / "extension.wasm")

    langs_src = ZED_EXT_SRC / "languages" / "octave"
    langs_dest = dest_dir / "languages" / "octave"
    if langs_dest.exists():
        shutil.rmtree(langs_dest)
    shutil.copytree(langs_src, langs_dest)

    grammars_dest = dest_dir / "grammars"
    grammars_dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(grammar_src, grammars_dest / "matlab.wasm")

    schemas_src = ZED_EXT_SRC / "debug_adapter_schemas"
    if schemas_src.is_dir():
        schemas_dest = dest_dir / "debug_adapter_schemas"
        if schemas_dest.exists():
            shutil.rmtree(schemas_dest)
        shutil.copytree(schemas_src, schemas_dest)

    lang_cfg = tomllib.loads((langs_src / "config.toml").read_text(encoding="utf-8"))
    lang_name = lang_cfg.get("name", "Octave")
    path_suffixes = lang_cfg.get("path_suffixes", ["m"])
    grammar_name = lang_cfg.get("grammar", "matlab")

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
            "id": ext_manifest.get("id", "octave"),
            "name": ext_manifest.get("name", "GNU Octave"),
            "version": ext_manifest.get("version", "0.1.0"),
            "schema_version": ext_manifest.get("schema_version", 1),
            "description": ext_manifest.get("description", ""),
            "repository": ext_manifest.get("repository", ""),
            "authors": ext_manifest.get("authors", ["flaxenox"]),
            "lib": {"kind": "Rust", "version": api_version},
            "themes": [],
            "icon_themes": [],
            "languages": ["languages/octave"],
            "grammars": {
                "matlab": {
                    "repository": grammar_repo,
                    "rev": grammar_rev,
                    "path": None,
                }
            },
            "language_servers": {
                "octave-lsp": {
                    "language": None,
                    "languages": [lang_name],
                    "language_ids": {},
                    "code_action_kinds": None,
                }
            },
            "context_servers": {},
            "slash_commands": {},
            "snippets": None,
            "capabilities": [],
            "debug_adapters": {
                "octave": {
                    "schema_path": "debug_adapter_schemas/octave.json",
                }
            },
        },
        "dev": False,
    }

    index_data.setdefault("languages", {})[lang_name] = {
        "extension": "octave",
        "path": "languages/octave",
        "matcher": {
            "path_suffixes": path_suffixes,
            "first_line_pattern": None,
            "modeline_aliases": [],
        },
        "hidden": False,
        "grammar": grammar_name,
        "query_files": _compute_query_mask(langs_src),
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
    parser.add_argument(
        "--matlab-grammar-wasm",
        type=Path,
        default=None,
        help="Optional path to a prebuilt tree-sitter-matlab .wasm grammar.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory for tree-sitter grammar sources and wasi-sdk.",
    )
    args = parser.parse_args()
    dest = install_extension(
        args.zed_data_dir,
        matlab_grammar_wasm=args.matlab_grammar_wasm,
        cache_dir=args.cache_dir,
    )
    print(f"Installed zed-octave to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
