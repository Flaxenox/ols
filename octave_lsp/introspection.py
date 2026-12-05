"""Octave runtime introspection service and documentation cache."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from octave_lsp.octave import OctaveClient, OctaveError, encode_octave_utf8_expr
from octave_lsp.texinfo import ParsedHelp, parse_octave_help

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WhichInfo:
    """Resolved symbol location returned by Octave `__which__`."""

    name: str
    file: str
    symbol_type: str


@dataclass(slots=True)
class IntrospectionCatalog:
    """Cached inventory of Octave built-in functions, load-path functions, and keywords."""

    builtins: set[str] = field(default_factory=set)
    load_path_functions: set[str] = field(default_factory=set)
    keywords: set[str] = field(default_factory=set)
    all_functions: list[str] = field(default_factory=list)
    warmed: bool = False


class OctaveIntrospector:
    """Queries and caches GNU Octave symbols, completion matches, and help docs."""

    def __init__(self, client: OctaveClient) -> None:
        self._client = client
        self.catalog = IntrospectionCatalog()
        self._doc_cache: dict[str, ParsedHelp | None] = {}
        self._which_cache: dict[str, WhichInfo] = {}
        self._member_cache: dict[str, tuple[list[str], list[str]]] = {}

    def invalidate_all(self) -> None:
        """Clear all cached Octave metadata (e.g., when Octave executable changes)."""
        self.catalog = IntrospectionCatalog()
        self._doc_cache.clear()
        self._which_cache.clear()
        self._member_cache.clear()

    async def ensure_warmed(self) -> IntrospectionCatalog:
        """Populate built-in, load-path function, and keyword inventories once."""
        if self.catalog.warmed:
            return self.catalog

        code = (
            "b = __builtins__();\n"
            "lf = __list_functions__();\n"
            "kw = __keywords__();\n"
            "for i = 1:numel(b); printf('B:%s\\n', b{i}); endfor\n"
            "for i = 1:numel(lf); printf('F:%s\\n', lf{i}); endfor\n"
            "for i = 1:numel(kw); printf('K:%s\\n', kw{i}); endfor\n"
        )
        try:
            raw = await self._client.evaluate(code)
        except OctaveError as exc:
            logger.warning("Failed warming Octave symbol catalog: %s", exc)
            return self.catalog

        builtins: set[str] = set()
        funcs: set[str] = set()
        keywords: set[str] = set()

        for line in raw.splitlines():
            if line.startswith("B:"):
                val = line[2:].strip()
                if val:
                    builtins.add(val)
            elif line.startswith("F:"):
                val = line[2:].strip()
                if val:
                    funcs.add(val)
            elif line.startswith("K:"):
                val = line[2:].strip()
                if val:
                    keywords.add(val)

        merged = sorted((builtins | funcs) - keywords)
        self.catalog = IntrospectionCatalog(
            builtins=builtins,
            load_path_functions=funcs,
            keywords=keywords,
            all_functions=merged,
            warmed=True,
        )
        logger.info(
            "Warmed Octave catalog: %d builtins, %d load-path functions, %d keywords",
            len(builtins),
            len(funcs),
            len(keywords),
        )
        return self.catalog

    async def completion_matches(self, prefix: str) -> list[str]:
        """Return Octave native `completion_matches` for a non-empty identifier prefix."""
        if not prefix:
            return []
        expr = encode_octave_utf8_expr(prefix)
        code = (
            "try\n"
            f"  m = completion_matches({expr});\n"
            "  for i = 1:numel(m); printf('%s\\n', m{i}); endfor\n"
            "catch\n"
            "end_try_catch\n"
        )
        try:
            raw = await self._client.evaluate(code, timeout=3.0)
        except OctaveError as exc:
            logger.debug("completion_matches failed for %r: %s", prefix, exc)
            return []

        results: list[str] = []
        seen: set[str] = set()
        for line in raw.splitlines():
            item = line.strip()
            if item and item not in seen:
                seen.add(item)
                results.append(item)
        return results

    def get_cached_doc(self, name: str) -> ParsedHelp | None:
        """Return cached ParsedHelp without blocking on Octave."""
        return self._doc_cache.get(name)

    async def get_doc(self, name: str) -> ParsedHelp | None:
        """Fetch and cache Octave documentation (`get_help_text`) for `name`."""
        if name in self._doc_cache:
            return self._doc_cache[name]

        expr = encode_octave_utf8_expr(name)
        code = (
            "try\n"
            f"  [txt, fmt] = get_help_text({expr});\n"
            "  if (!isempty(txt))\n"
            "    printf('__FMT__:%s\\n', fmt);\n"
            "    printf('%s\\n', txt);\n"
            "  endif\n"
            "catch\n"
            "end_try_catch\n"
        )
        try:
            raw = await self._client.evaluate(code, timeout=5.0)
        except OctaveError as exc:
            logger.debug("get_help_text failed for %r: %s", name, exc)
            return None

        lines = raw.splitlines()
        fmt = "plain text"
        text_lines: list[str] = []
        for line in lines:
            if line.startswith("__FMT__:") and not text_lines:
                fmt = line[len("__FMT__:") :].strip() or "plain text"
            else:
                text_lines.append(line)

        raw_text = "\n".join(text_lines).strip()
        if not raw_text:
            self._doc_cache[name] = None
            return None

        parsed = parse_octave_help(name, raw_text, fmt=fmt)
        self._doc_cache[name] = parsed
        return parsed

    async def which(self, name: str) -> WhichInfo | None:
        """Resolve symbol file & type using Octave `__which__`."""
        if name in self._which_cache:
            return self._which_cache[name]

        expr = encode_octave_utf8_expr(name)
        code = (
            "try\n"
            f"  w = __which__({expr});\n"
            "  printf('FILE:%s\\n', w.file);\n"
            "  printf('TYPE:%s\\n', w.type);\n"
            "catch\n"
            "end_try_catch\n"
        )
        try:
            raw = await self._client.evaluate(code, timeout=3.0)
        except OctaveError:
            return None

        file_path = ""
        sym_type = ""
        for line in raw.splitlines():
            if line.startswith("FILE:"):
                file_path = line[5:].strip()
            elif line.startswith("TYPE:"):
                sym_type = line[5:].strip()

        info = WhichInfo(name=name, file=file_path, symbol_type=sym_type)
        self._which_cache[name] = info
        return info

    async def get_class_members(self, class_name: str) -> tuple[list[str], list[str]]:
        """Query properties and methods for a known Octave class via Octave introspection."""
        if class_name in self._member_cache:
            return self._member_cache[class_name]

        expr = encode_octave_utf8_expr(class_name)
        code = (
            "try\n"
            f"  if (exist({expr}, 'class'))\n"
            f"    p = properties({expr});\n"
            "    for i = 1:numel(p); printf('P:%s\\n', p{i}); endfor\n"
            f"    m = methods({expr});\n"
            "    for i = 1:numel(m); printf('M:%s\\n', m{i}); endfor\n"
            "  endif\n"
            "catch\n"
            "end_try_catch\n"
        )
        try:
            raw = await self._client.evaluate(code, timeout=3.0)
        except OctaveError:
            return ([], [])

        props: list[str] = []
        methods: list[str] = []
        for line in raw.splitlines():
            if line.startswith("P:"):
                val = line[2:].strip()
                if val:
                    props.append(val)
            elif line.startswith("M:"):
                val = line[2:].strip()
                if val:
                    methods.append(val)

        result = (props, methods)
        if props or methods:
            self._member_cache[class_name] = result
        return result
