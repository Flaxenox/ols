"""Configuration definitions for the GNU Octave Language Server."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class ServerConfig:
    """Runtime settings for the GNU Octave language server."""

    octave_path: str = "octave-cli"
    request_timeout: float = 10.0
    startup_timeout: float = 10.0
    min_octave_major: int = 6
    log_level: str = "INFO"
    extra_paths: list[str] = field(default_factory=list)
    diagnostics_enabled: bool = True
    diagnostics_debounce_ms: int = 180
    lint_missing_semicolon: bool = True
    lint_unused_variables: bool = True
    lint_undefined_symbols: bool = True
    indent_size: int = 2
    insert_spaces: bool = True

    @classmethod
    def from_env(cls) -> ServerConfig:
        """Create configuration populated from environment variables."""
        cfg = cls()
        if octave_path := os.environ.get("OCTAVE_LSP_OCTAVE_PATH"):
            cfg.octave_path = octave_path
        if log_level := os.environ.get("OCTAVE_LSP_LOG_LEVEL"):
            cfg.log_level = log_level.upper()
        if timeout := os.environ.get("OCTAVE_LSP_TIMEOUT"):
            try:
                parsed = float(timeout)
                if parsed > 0:
                    cfg.request_timeout = parsed
            except ValueError:
                pass
        return cfg

    def update_from_mapping(self, data: dict[str, Any] | None) -> None:
        """Update fields in place from a client settings mapping."""
        if not isinstance(data, dict):
            return

        # Support both flat settings and nested {"octave": {...}} settings.
        source = data.get("octave") if isinstance(data.get("octave"), dict) else data

        if isinstance(source.get("octavePath"), str) and source["octavePath"].strip():
            self.octave_path = source["octavePath"].strip()
        elif isinstance(source.get("octave_path"), str) and source["octave_path"].strip():
            self.octave_path = source["octave_path"].strip()

        timeout = source.get("requestTimeout", source.get("request_timeout"))
        if isinstance(timeout, (int, float)) and timeout > 0:
            self.request_timeout = float(timeout)

        log_level = source.get("logLevel", source.get("log_level"))
        if isinstance(log_level, str) and log_level.strip():
            self.log_level = log_level.strip().upper()

        extra_paths = source.get("extraPaths", source.get("extra_paths"))
        if isinstance(extra_paths, list):
            self.extra_paths = [str(p) for p in extra_paths if isinstance(p, str) and p.strip()]

        diag_enabled = source.get("diagnosticsEnabled", source.get("diagnostics_enabled"))
        if isinstance(diag_enabled, bool):
            self.diagnostics_enabled = diag_enabled

        debounce = source.get("diagnosticsDebounceMs", source.get("diagnostics_debounce_ms"))
        if isinstance(debounce, int) and debounce >= 0:
            self.diagnostics_debounce_ms = debounce

        lint_semi = source.get("lintMissingSemicolon", source.get("lint_missing_semicolon"))
        if isinstance(lint_semi, bool):
            self.lint_missing_semicolon = lint_semi

        lint_unused = source.get("lintUnusedVariables", source.get("lint_unused_variables"))
        if isinstance(lint_unused, bool):
            self.lint_unused_variables = lint_unused

        lint_undef = source.get("lintUndefinedSymbols", source.get("lint_undefined_symbols"))
        if isinstance(lint_undef, bool):
            self.lint_undefined_symbols = lint_undef

        indent_size = source.get("indentSize", source.get("indent_size"))
        if isinstance(indent_size, int) and 1 <= indent_size <= 8:
            self.indent_size = indent_size

        insert_spaces = source.get("insertSpaces", source.get("insert_spaces"))
        if isinstance(insert_spaces, bool):
            self.insert_spaces = insert_spaces
