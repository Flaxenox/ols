"""Tests for the zed-octave extension manifest and installer script."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INSTALLER_PATH = PROJECT_ROOT / "scripts" / "install_zed_extension.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_zed_extension", INSTALLER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_zed_extension_manifest_and_language_files_consistent() -> None:
    ext_dir = PROJECT_ROOT / "zed-octave"
    ext_manifest = tomllib.loads((ext_dir / "extension.toml").read_text(encoding="utf-8"))
    lang_cfg = tomllib.loads(
        (ext_dir / "languages" / "octave" / "config.toml").read_text(encoding="utf-8")
    )

    assert ext_manifest["id"] == "octave"
    assert lang_cfg["name"] == "Octave"
    assert lang_cfg["grammar"] in ext_manifest["grammars"]
    assert "Octave" in ext_manifest["language_servers"]["octave-lsp"]["languages"]
    schema_rel = ext_manifest["debug_adapters"]["octave"]["schema_path"]
    assert (ext_dir / schema_rel).is_file()


def test_install_zed_extension_installs_grammar_and_lib_metadata(tmp_path: Path) -> None:
    installer = _load_installer()
    zed_data = tmp_path / "zed"
    fake_grammar = tmp_path / "matlab.wasm"
    fake_grammar.write_bytes(b"\x00asm\x01\x00\x00\x00")

    dest = installer.install_extension(
        zed_data_dir=zed_data,
        matlab_grammar_wasm=fake_grammar,
        cache_dir=tmp_path / "cache",
    )

    assert (dest / "extension.wasm").is_file()
    assert (dest / "grammars" / "matlab.wasm").read_bytes() == fake_grammar.read_bytes()
    assert (dest / "languages" / "octave" / "config.toml").is_file()
    assert (dest / "debug_adapter_schemas" / "octave.json").is_file()

    installed_manifest = tomllib.loads((dest / "extension.toml").read_text(encoding="utf-8"))
    assert installed_manifest["lib"]["kind"] == "Rust"
    assert installed_manifest["lib"]["version"] == "0.7.0"

    index = json.loads((zed_data / "extensions" / "index.json").read_text(encoding="utf-8"))
    assert index["extensions"]["octave"]["dev"] is False
    assert index["extensions"]["octave"]["manifest"]["lib"] == {
        "kind": "Rust",
        "version": "0.7.0",
    }
    assert index["languages"]["Octave"]["grammar"] == "matlab"
    assert index["languages"]["Octave"]["query_files"] == 47


def test_install_zed_extension_uses_cached_grammar_without_network(tmp_path: Path) -> None:
    installer = _load_installer()
    ext_manifest = tomllib.loads(
        (PROJECT_ROOT / "zed-octave" / "extension.toml").read_text(encoding="utf-8")
    )
    rev = ext_manifest["grammars"]["matlab"]["rev"]

    cache_dir = tmp_path / "cache"
    cached_grammar = cache_dir / "grammars" / f"matlab-{rev}.wasm"
    cached_grammar.parent.mkdir(parents=True, exist_ok=True)
    cached_grammar.write_bytes(b"\x00asm\x01\x00\x00\x00cached")

    zed_data = tmp_path / "zed"
    dest = installer.install_extension(zed_data_dir=zed_data, cache_dir=cache_dir)
    assert (dest / "grammars" / "matlab.wasm").read_bytes() == b"\x00asm\x01\x00\x00\x00cached"


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
def test_zed_octave_cargo_check_wasm32_wasip2() -> None:
    proc = subprocess.run(
        ["cargo", "check", "--target", "wasm32-wasip2"],
        cwd=PROJECT_ROOT / "zed-octave",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
