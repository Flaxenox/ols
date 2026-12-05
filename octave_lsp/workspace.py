"""Workspace indexing and incremental document store for GNU Octave files."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from pygls.uris import from_fs_path, to_fs_path

from octave_lsp.parser import (
    ClassSymbol,
    FunctionSymbol,
    ParseResult,
    parse_document,
)

logger = logging.getLogger(__name__)

_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "target",
        ".pytest_cache",
    }
)


@dataclass(slots=True)
class IndexedFile:
    """Parsed metadata for a single `.m` file in memory or on disk."""

    uri: str
    path: Path | None
    text: str
    parse_result: ParseResult
    is_open: bool = False
    version: int | None = None
    mtime_ns: int = 0


class WorkspaceIndex:
    """Maintains parsed symbol tables incrementally across open and closed `.m` files."""

    def __init__(self, max_file_bytes: int = 2_000_000) -> None:
        self._roots: list[Path] = []
        self._files: dict[str, IndexedFile] = {}
        self._max_file_bytes = max_file_bytes

    @property
    def roots(self) -> list[Path]:
        return list(self._roots)

    def set_roots(self, root_uris: list[str]) -> None:
        roots: list[Path] = []
        for uri in root_uris:
            fs_path = to_fs_path(uri)
            if fs_path:
                p = Path(fs_path)
                if p.is_dir():
                    roots.append(p)
        self._roots = roots

    def index_workspace(self) -> int:
        """Scan configured workspace roots incrementally (skipping unchanged files)."""
        indexed_count = 0
        seen_uris: set[str] = set()

        for root in self._roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".")]
                for fname in filenames:
                    if not fname.endswith(".m"):
                        continue
                    fpath = Path(dirpath) / fname
                    uri = from_fs_path(str(fpath))
                    if not uri:
                        continue
                    seen_uris.add(uri)
                    existing = self._files.get(uri)
                    if existing is not None and existing.is_open:
                        continue
                    try:
                        stat = fpath.stat()
                    except OSError:
                        continue
                    if stat.st_size > self._max_file_bytes:
                        continue
                    if existing is not None and existing.mtime_ns == stat.st_mtime_ns:
                        continue
                    try:
                        text = fpath.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    self._files[uri] = IndexedFile(
                        uri=uri,
                        path=fpath,
                        text=text,
                        parse_result=parse_document(text),
                        is_open=False,
                        mtime_ns=stat.st_mtime_ns,
                    )
                    indexed_count += 1

        # Remove closed files that were deleted from disk
        for uri in list(self._files):
            entry = self._files[uri]
            if not entry.is_open and uri not in seen_uris:
                if entry.path is None or not entry.path.exists():
                    del self._files[uri]

        logger.info("Indexed %d workspace .m files (total tracked=%d)", indexed_count, len(self._files))
        return indexed_count

    def open_document(self, uri: str, text: str, version: int | None = None) -> IndexedFile:
        fs_path = to_fs_path(uri)
        path = Path(fs_path) if fs_path else None
        entry = IndexedFile(
            uri=uri,
            path=path,
            text=text,
            parse_result=parse_document(text),
            is_open=True,
            version=version,
        )
        self._files[uri] = entry
        return entry

    def update_document(self, uri: str, text: str, version: int | None = None) -> IndexedFile:
        fs_path = to_fs_path(uri)
        path = Path(fs_path) if fs_path else None
        entry = IndexedFile(
            uri=uri,
            path=path,
            text=text,
            parse_result=parse_document(text),
            is_open=True,
            version=version,
        )
        self._files[uri] = entry
        return entry

    def close_document(self, uri: str) -> None:
        entry = self._files.get(uri)
        if entry is None:
            return
        if entry.path is not None and entry.path.is_file():
            try:
                stat = entry.path.stat()
                text = entry.path.read_text(encoding="utf-8", errors="replace")
                self._files[uri] = IndexedFile(
                    uri=uri,
                    path=entry.path,
                    text=text,
                    parse_result=parse_document(text),
                    is_open=False,
                    mtime_ns=stat.st_mtime_ns,
                )
                return
            except OSError:
                pass
        del self._files[uri]

    def refresh_file(self, uri: str) -> None:
        """Refresh a closed file from disk (e.g., on file watcher events)."""
        existing = self._files.get(uri)
        if existing is not None and existing.is_open:
            return
        fs_path = to_fs_path(uri)
        if not fs_path:
            return
        fpath = Path(fs_path)
        if not fpath.is_file():
            self._files.pop(uri, None)
            return
        try:
            stat = fpath.stat()
            if stat.st_size > self._max_file_bytes:
                return
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        self._files[uri] = IndexedFile(
            uri=uri,
            path=fpath,
            text=text,
            parse_result=parse_document(text),
            is_open=False,
            mtime_ns=stat.st_mtime_ns,
        )

    def get(self, uri: str) -> IndexedFile | None:
        return self._files.get(uri)

    def all_entries(self) -> list[IndexedFile]:
        return list(self._files.values())

    def find_function(self, name: str, current_uri: str | None = None) -> list[tuple[IndexedFile, FunctionSymbol]]:
        """Find function definitions matching `name` across current and workspace files."""
        matches: list[tuple[IndexedFile, FunctionSymbol]] = []
        if current_uri and (cur := self._files.get(current_uri)) is not None:
            for fn in cur.parse_result.all_functions():
                if fn.name == name:
                    matches.append((cur, fn))

        for entry in self._files.values():
            if entry.uri == current_uri:
                continue
            # In Octave/MATLAB, external callers invoke the primary function (or filename)
            stem = entry.path.stem if entry.path else ""
            top_funcs = entry.parse_result.functions
            if top_funcs and (top_funcs[0].name == name or stem == name):
                matches.append((entry, top_funcs[0]))
        return matches

    def find_class(self, name: str) -> list[tuple[IndexedFile, ClassSymbol]]:
        matches: list[tuple[IndexedFile, ClassSymbol]] = []
        for entry in self._files.values():
            for cls in entry.parse_result.classes:
                if cls.name == name:
                    matches.append((entry, cls))
        return matches

    def workspace_functions(self, exclude_uri: str | None = None) -> list[tuple[IndexedFile, FunctionSymbol]]:
        """Return callable functions visible across workspace files."""
        items: list[tuple[IndexedFile, FunctionSymbol]] = []
        for entry in self._files.values():
            if entry.uri == exclude_uri:
                continue
            if entry.parse_result.functions:
                items.append((entry, entry.parse_result.functions[0]))
        return items

    def workspace_classes(self) -> list[tuple[IndexedFile, ClassSymbol]]:
        items: list[tuple[IndexedFile, ClassSymbol]] = []
        for entry in self._files.values():
            for cls in entry.parse_result.classes:
                items.append((entry, cls))
        return items
