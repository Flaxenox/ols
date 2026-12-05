"""Scope-aware code navigation, references, highlights, and rename for GNU Octave."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from lsprotocol import types
from pygls.uris import from_fs_path

from octave_lsp.introspection import OctaveIntrospector
from octave_lsp.parser import (
    _KEYWORDS,
    ClassSymbol,
    FunctionSymbol,
    ParseResult,
    Position,
    Range,
    Token,
    TokenKind,
    _split_logical_lines,
    word_at_position,
)
from octave_lsp.workspace import IndexedFile, WorkspaceIndex

_VALID_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _to_lsp_range(rng: Range) -> types.Range:
    return types.Range(
        start=types.Position(line=rng.start.line, character=rng.start.character),
        end=types.Position(line=rng.end.line, character=rng.end.character),
    )


def _pos_in_range(line: int, col: int, rng: Range) -> bool:
    if line < rng.start.line or line > rng.end.line:
        return False
    if line == rng.start.line and col < rng.start.character:
        return False
    if line == rng.end.line and col >= rng.end.character:
        return False
    return True


def _is_in_comment_or_string(parsed: ParseResult, line: int, col: int) -> bool:
    for tok in parsed.tokens:
        if tok.range.start.line > line:
            break
        if tok.kind in (TokenKind.COMMENT, TokenKind.STRING) and _pos_in_range(line, col, tok.range):
            return True
    return False


@dataclass(slots=True)
class _Occurrence:
    uri: str
    range: Range
    is_write: bool
    is_declaration: bool = False


@dataclass(slots=True)
class _ResolvedTarget:
    kind: str  # "local_var", "script_var", "local_fn", "ws_fn", "ws_class", "class_member", "struct_field", "octave_file"
    name: str
    word_range: Range
    def_uri: str | None = None
    def_range: Range | None = None
    scope_fn: FunctionSymbol | None = None
    scope_entry: IndexedFile | None = None
    target_class: ClassSymbol | None = None
    member_owner_var: str | None = None


def _parent_function_chain(parsed: ParseResult, fn: FunctionSymbol) -> list[FunctionSymbol]:
    """Return `[outermost, ..., fn]` containing `fn`."""
    chain: list[FunctionSymbol] = []
    for candidate in parsed.all_functions():
        if (
            candidate.range.start.line <= fn.range.start.line
            and candidate.range.end.line >= fn.range.end.line
        ):
            chain.append(candidate)
    chain.sort(key=lambda f: f.range.start.line)
    return chain


def _is_primary_file_function(entry: IndexedFile, fn: FunctionSymbol) -> bool:
    """Return True if `fn` is the externally callable primary function of `entry`."""
    if fn.is_method:
        return False
    top_funcs = entry.parse_result.functions
    return bool(top_funcs) and top_funcs[0] is fn


def _find_declaration_in_scope(
    entry: IndexedFile, word: str, line: int, enclosing_fn: FunctionSymbol | None
) -> _ResolvedTarget | None:
    """Check if cursor is directly on a function or class declaration header."""
    parsed = entry.parse_result
    for cls in parsed.classes:
        if cls.name == word and _pos_in_range(line, cls.name_range.start.character, cls.name_range):
            return _ResolvedTarget(
                kind="ws_class",
                name=word,
                word_range=cls.name_range,
                def_uri=entry.uri,
                def_range=cls.name_range,
                target_class=cls,
                scope_entry=entry,
            )
        for prop in cls.properties:
            if prop.name == word and line == prop.range.start.line:
                return _ResolvedTarget(
                    kind="class_member",
                    name=word,
                    word_range=prop.range,
                    def_uri=entry.uri,
                    def_range=prop.range,
                    target_class=cls,
                    scope_entry=entry,
                )

    for fn in parsed.all_functions():
        if fn.name == word and line == fn.name_range.start.line:
            if fn.is_method and fn.class_name:
                cls = next((c for c in parsed.classes if c.name == fn.class_name), None)
                return _ResolvedTarget(
                    kind="class_member",
                    name=word,
                    word_range=fn.name_range,
                    def_uri=entry.uri,
                    def_range=fn.name_range,
                    target_class=cls,
                    scope_fn=fn,
                    scope_entry=entry,
                )
            if _is_primary_file_function(entry, fn):
                return _ResolvedTarget(
                    kind="ws_fn",
                    name=word,
                    word_range=fn.name_range,
                    def_uri=entry.uri,
                    def_range=fn.name_range,
                    scope_fn=fn,
                    scope_entry=entry,
                )
            return _ResolvedTarget(
                kind="local_fn",
                name=word,
                word_range=fn.name_range,
                def_uri=entry.uri,
                def_range=fn.name_range,
                scope_fn=fn,
                scope_entry=entry,
            )

    return None


def _resolve_inferred_class(
    root_var: str,
    enclosing_fn: FunctionSymbol | None,
    parsed: ParseResult,
    workspace: WorkspaceIndex,
) -> tuple[IndexedFile, ClassSymbol] | None:
    cls_name: str | None = None
    if enclosing_fn is not None:
        if root_var in enclosing_fn.variables:
            cls_name = enclosing_fn.variables[root_var].inferred_class
        if cls_name is None and root_var == "obj" and enclosing_fn.class_name:
            cls_name = enclosing_fn.class_name
    elif root_var in parsed.script_variables:
        cls_name = parsed.script_variables[root_var].inferred_class

    for candidate in [c for c in (cls_name, root_var) if c and c != "struct"]:
        matches = workspace.find_class(candidate)
        if matches:
            return matches[0]
    return None


async def _resolve_symbol(
    uri: str,
    text: str,
    position: types.Position,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> _ResolvedTarget | None:
    entry = workspace.get(uri)
    if entry is None:
        entry = workspace.open_document(uri, text)
    parsed = entry.parse_result

    if _is_in_comment_or_string(parsed, position.line, position.character):
        return None

    found = word_at_position(parsed.lines, position.line, position.character)
    if found is None:
        return None
    word, word_range = found
    if word in _KEYWORDS:
        return None

    line_text = parsed.lines[position.line]
    before = line_text[: word_range.start.character]
    after = line_text[word_range.end.character :].lstrip()
    enclosing_fn = parsed.enclosing_function(position.line)

    # 1. Dotted member access (`obj.method`, `mdl.gain`, `cfg.alpha`)
    dot_match = re.search(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\.$", before)
    if dot_match:
        base_expr = dot_match.group(1)
        root_var = base_expr.split(".")[0]
        cls_match = _resolve_inferred_class(root_var, enclosing_fn, parsed, workspace)
        if cls_match is not None:
            cls_entry, cls = cls_match
            for prop in cls.properties:
                if prop.name == word:
                    return _ResolvedTarget(
                        kind="class_member",
                        name=word,
                        word_range=word_range,
                        def_uri=cls_entry.uri,
                        def_range=prop.range,
                        target_class=cls,
                        scope_entry=cls_entry,
                    )
            for method in cls.methods:
                if method.name == word:
                    return _ResolvedTarget(
                        kind="class_member",
                        name=word,
                        word_range=word_range,
                        def_uri=cls_entry.uri,
                        def_range=method.name_range,
                        target_class=cls,
                        scope_fn=method,
                        scope_entry=cls_entry,
                    )

        # Struct field fallback: find first assignment `base.word = ...` in scope
        first_field_rng = _find_first_struct_field_def(
            parsed, enclosing_fn, root_var, word
        )
        if first_field_rng is not None:
            return _ResolvedTarget(
                kind="struct_field",
                name=word,
                word_range=word_range,
                def_uri=entry.uri,
                def_range=first_field_rng,
                scope_fn=enclosing_fn,
                scope_entry=entry,
                member_owner_var=root_var,
            )
        return None

    # 2. Direct declaration header (`function ...`, `classdef ...`, `properties`)
    decl_target = _find_declaration_in_scope(entry, word, position.line, enclosing_fn)
    if decl_target is not None:
        return decl_target

    is_handle = before.rstrip().endswith("@")
    is_call = after.startswith("(")

    # 3. Inside function scope: check local & captured variables (unless function handle `@fn`)
    if enclosing_fn is not None and not is_handle:
        chain = _parent_function_chain(parsed, enclosing_fn)
        # Walk from innermost to outermost function for lexical variable resolution
        for fn_scope in reversed(chain):
            if word in fn_scope.variables:
                var = fn_scope.variables[word]
                return _ResolvedTarget(
                    kind="local_var",
                    name=word,
                    word_range=word_range,
                    def_uri=entry.uri,
                    def_range=var.range,
                    scope_fn=fn_scope,
                    scope_entry=entry,
                )
        # Check nested functions directly inside chain or subfunctions in file
        for fn_scope in reversed(chain):
            for nested in fn_scope.nested_functions:
                if nested.name == word:
                    return _ResolvedTarget(
                        kind="local_fn",
                        name=word,
                        word_range=word_range,
                        def_uri=entry.uri,
                        def_range=nested.name_range,
                        scope_fn=nested,
                        scope_entry=entry,
                    )

    # 4. File-level subfunctions (visible anywhere inside the same .m file)
    for fn in parsed.functions:
        if fn.name == word:
            kind = "ws_fn" if _is_primary_file_function(entry, fn) else "local_fn"
            return _ResolvedTarget(
                kind=kind,
                name=word,
                word_range=word_range,
                def_uri=entry.uri,
                def_range=fn.name_range,
                scope_fn=fn,
                scope_entry=entry,
            )

    # 5. Script-level variable (only when in script scope and not clearly a workspace function/class)
    if enclosing_fn is None and not is_handle and word in parsed.script_variables:
        var = parsed.script_variables[word]
        # If `word(...)` matches a workspace function and isn't assigned as a local var, prefer function
        if not (is_call and workspace.find_function(word, current_uri=uri)):
            return _ResolvedTarget(
                kind="script_var",
                name=word,
                word_range=word_range,
                def_uri=entry.uri,
                def_range=var.range,
                scope_entry=entry,
            )

    # 6. Cross-file workspace functions
    ws_funcs = workspace.find_function(word, current_uri=uri)
    if ws_funcs:
        def_entry, def_fn = ws_funcs[0]
        return _ResolvedTarget(
            kind="ws_fn",
            name=word,
            word_range=word_range,
            def_uri=def_entry.uri,
            def_range=def_fn.name_range,
            scope_fn=def_fn,
            scope_entry=def_entry,
        )

    # 7. Cross-file workspace classes
    ws_classes = workspace.find_class(word)
    if ws_classes:
        cls_entry, cls = ws_classes[0]
        return _ResolvedTarget(
            kind="ws_class",
            name=word,
            word_range=word_range,
            def_uri=cls_entry.uri,
            def_range=cls.name_range,
            target_class=cls,
            scope_entry=cls_entry,
        )

    # 8. Octave stdlib `.m` file via `__which__` (for Go-to-Definition)
    which_info = await introspector.which(word)
    if which_info and which_info.file and which_info.file.endswith(".m"):
        p = Path(which_info.file)
        if p.is_file():
            target_uri = from_fs_path(str(p))
            if target_uri:
                return _ResolvedTarget(
                    kind="octave_file",
                    name=word,
                    word_range=word_range,
                    def_uri=target_uri,
                    def_range=Range(Position(0, 0), Position(0, 0)),
                )

    return None


def _find_first_struct_field_def(
    parsed: ParseResult,
    enclosing_fn: FunctionSymbol | None,
    root_var: str,
    field_name: str,
) -> Range | None:
    """Locate the first occurrence (preferring writes) of `<root_var>.<field_name>`."""
    first_read: Range | None = None
    tokens = parsed.tokens
    min_line = enclosing_fn.range.start.line if enclosing_fn else 0
    max_line = enclosing_fn.range.end.line if enclosing_fn else len(parsed.lines)

    for i in range(len(tokens) - 2):
        t0, t1, t2 = tokens[i], tokens[i + 1], tokens[i + 2]
        if t0.range.start.line < min_line or t0.range.start.line > max_line:
            continue
        if (
            t0.kind == TokenKind.IDENT
            and t0.text == root_var
            and t1.kind == TokenKind.DOT
            and t2.kind == TokenKind.IDENT
            and t2.text == field_name
        ):
            # Check if followed by '='
            if i + 3 < len(tokens) and tokens[i + 3].kind == TokenKind.EQUALS:
                return t2.range
            if first_read is None:
                first_read = t2.range
    return first_read


def _classify_write_tokens(stmts: list[list[Token]]) -> set[tuple[int, int]]:
    """Return `(line, start_col)` positions of identifier tokens that are write targets."""
    writes: set[tuple[int, int]] = set()
    for stmt in stmts:
        if not stmt:
            continue
        head = stmt[0]
        if head.kind == TokenKind.IDENT and head.text == "function":
            eq_idx = next((i for i, t in enumerate(stmt) if t.kind == TokenKind.EQUALS), None)
            lparen_idx = next((i for i, t in enumerate(stmt) if t.kind == TokenKind.LPAREN), None)
            for i, t in enumerate(stmt):
                if t.kind == TokenKind.IDENT and i > 0:
                    if eq_idx is not None and i < eq_idx:
                        writes.add((t.range.start.line, t.range.start.character))
                    elif lparen_idx is not None and i > lparen_idx:
                        writes.add((t.range.start.line, t.range.start.character))
                    elif i == (eq_idx + 1 if eq_idx is not None and (lparen_idx is None or eq_idx < lparen_idx) else 1):
                        writes.add((t.range.start.line, t.range.start.character))
            continue

        if head.kind == TokenKind.IDENT and head.text in ("for", "parfor"):
            if len(stmt) >= 3 and stmt[1].kind == TokenKind.IDENT and stmt[2].kind == TokenKind.EQUALS:
                writes.add((stmt[1].range.start.line, stmt[1].range.start.character))
            continue

        if head.kind == TokenKind.IDENT and head.text == "catch":
            if len(stmt) >= 2 and stmt[1].kind == TokenKind.IDENT:
                writes.add((stmt[1].range.start.line, stmt[1].range.start.character))
            continue

        if head.kind == TokenKind.IDENT and head.text in ("global", "persistent"):
            for t in stmt[1:]:
                if t.kind == TokenKind.IDENT:
                    writes.add((t.range.start.line, t.range.start.character))
            continue

        # Split by semicolons at depth 0 for multi-statement lines
        sub: list[Token] = []
        depth = 0
        subs: list[list[Token]] = []
        for t in stmt:
            if t.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                depth += 1
            elif t.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                depth = max(0, depth - 1)
            if t.kind == TokenKind.SEMICOLON and depth == 0:
                if sub:
                    subs.append(sub)
                    sub = []
            else:
                sub.append(t)
        if sub:
            subs.append(sub)

        for s in subs:
            while s and s[0].kind == TokenKind.IDENT and s[0].text in ("else", "otherwise"):
                s = s[1:]
            d = 0
            eq_i: int | None = None
            for i, t in enumerate(s):
                if t.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                    d += 1
                elif t.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                    d = max(0, d - 1)
                elif t.kind == TokenKind.EQUALS and d == 0:
                    eq_i = i
                    break
            if eq_i is None or eq_i == 0:
                continue
            lhs = s[:eq_i]
            if lhs[0].kind == TokenKind.LBRACKET:
                for t in lhs:
                    if t.kind == TokenKind.IDENT and t.text != "~":
                        writes.add((t.range.start.line, t.range.start.character))
            elif len(lhs) == 1 and lhs[0].kind == TokenKind.IDENT:
                writes.add((lhs[0].range.start.line, lhs[0].range.start.character))
            elif (
                len(lhs) >= 3
                and lhs[-1].kind == TokenKind.IDENT
                and lhs[-2].kind == TokenKind.DOT
            ):
                writes.add((lhs[-1].range.start.line, lhs[-1].range.start.character))

    return writes


def _collect_occurrences(
    target: _ResolvedTarget,
    workspace: WorkspaceIndex,
    entries_override: list[IndexedFile] | None = None,
) -> list[_Occurrence]:
    """Collect all scope-accurate occurrences of `target` across relevant files."""
    occurrences: list[_Occurrence] = []
    name = target.name

    def _scan_entry(entry: IndexedFile) -> None:
        parsed = entry.parse_result
        tokens = parsed.tokens
        writes = _classify_write_tokens(_split_logical_lines(tokens))

        if target.kind == "local_var":
            assert target.scope_fn is not None and target.scope_entry is not None
            if entry.uri != target.scope_entry.uri:
                return
            scope_fn = target.scope_fn
            # Nested functions that re-declare `name` shadow the outer variable
            shadow_ranges = [
                nf.range
                for nf in parsed.all_functions()
                if nf is not scope_fn
                and nf.range.start.line >= scope_fn.range.start.line
                and nf.range.end.line <= scope_fn.range.end.line
                and name in nf.variables
            ]
            for i, tok in enumerate(tokens):
                if tok.kind != TokenKind.IDENT or tok.text != name:
                    continue
                line = tok.range.start.line
                if line < scope_fn.range.start.line or line > scope_fn.range.end.line:
                    continue
                if any(sr.start.line <= line <= sr.end.line for sr in shadow_ranges):
                    continue
                prev = tokens[i - 1] if i > 0 else None
                if prev is not None and (prev.kind == TokenKind.DOT or prev.text == "@"):
                    continue
                # Don't match the `function` name itself if a variable happens to share the function's name
                enc = parsed.enclosing_function(line)
                if enc is not None and line == enc.name_range.start.line and tok.range == enc.name_range:
                    continue
                is_decl = target.def_range is not None and tok.range == target.def_range
                is_w = (line, tok.range.start.character) in writes
                occurrences.append(
                    _Occurrence(uri=entry.uri, range=tok.range, is_write=is_w, is_declaration=is_decl)
                )
            return

        if target.kind == "script_var":
            if target.scope_entry is None or entry.uri != target.scope_entry.uri:
                return
            for i, tok in enumerate(tokens):
                if tok.kind != TokenKind.IDENT or tok.text != name:
                    continue
                line = tok.range.start.line
                if parsed.enclosing_function(line) is not None:
                    continue
                prev = tokens[i - 1] if i > 0 else None
                if prev is not None and (prev.kind == TokenKind.DOT or prev.text == "@"):
                    continue
                is_decl = target.def_range is not None and tok.range == target.def_range
                is_w = (line, tok.range.start.character) in writes
                occurrences.append(
                    _Occurrence(uri=entry.uri, range=tok.range, is_write=is_w, is_declaration=is_decl)
                )
            return

        if target.kind == "local_fn":
            if target.scope_entry is None or entry.uri != target.scope_entry.uri or target.scope_fn is None:
                return
            # Nested function visible inside its parent function; subfunction visible across the file
            parent_chain = _parent_function_chain(parsed, target.scope_fn)
            if len(parent_chain) >= 2:
                vis_start = parent_chain[-2].range.start.line
                vis_end = parent_chain[-2].range.end.line
            else:
                vis_start = 0
                vis_end = len(parsed.lines)

            for i, tok in enumerate(tokens):
                if tok.kind != TokenKind.IDENT or tok.text != name:
                    continue
                line = tok.range.start.line
                if line < vis_start or line > vis_end:
                    continue
                prev = tokens[i - 1] if i > 0 else None
                if prev is not None and prev.kind == TokenKind.DOT:
                    continue
                enc = parsed.enclosing_function(line)
                if enc is not None and enc is not target.scope_fn and name in enc.variables:
                    continue
                is_decl = tok.range == target.scope_fn.name_range
                occurrences.append(
                    _Occurrence(
                        uri=entry.uri,
                        range=tok.range,
                        is_write=is_decl,
                        is_declaration=is_decl,
                    )
                )
            return

        if target.kind == "ws_fn":
            for i, tok in enumerate(tokens):
                if tok.kind != TokenKind.IDENT or tok.text != name:
                    continue
                line = tok.range.start.line
                prev = tokens[i - 1] if i > 0 else None
                if prev is not None and prev.kind == TokenKind.DOT:
                    continue
                enc = parsed.enclosing_function(line)
                is_handle = prev is not None and prev.text == "@"
                if enc is not None and not is_handle:
                    # Skip if shadowed by local variable or local subfunction/nested function
                    chain = _parent_function_chain(parsed, enc)
                    if any(name in f.variables for f in chain) and tok.range != enc.name_range:
                        continue
                    if (
                        entry.uri != (target.def_uri or "")
                        and any(f.name == name and not _is_primary_file_function(entry, f) for f in parsed.all_functions())
                    ):
                        continue
                elif enc is None and not is_handle and name in parsed.script_variables:
                    # In a script where `name` is assigned as a variable and not called with `(`
                    nxt = tokens[i + 1] if i + 1 < len(tokens) else None
                    if nxt is None or nxt.kind != TokenKind.LPAREN:
                        continue
                is_decl = (
                    entry.uri == target.def_uri
                    and target.def_range is not None
                    and tok.range == target.def_range
                )
                occurrences.append(
                    _Occurrence(
                        uri=entry.uri,
                        range=tok.range,
                        is_write=is_decl,
                        is_declaration=is_decl,
                    )
                )
            return

        if target.kind == "ws_class":
            for i, tok in enumerate(tokens):
                if tok.kind != TokenKind.IDENT or tok.text != name:
                    continue
                line = tok.range.start.line
                prev = tokens[i - 1] if i > 0 else None
                if prev is not None and prev.kind == TokenKind.DOT:
                    continue
                enc = parsed.enclosing_function(line)
                if enc is not None and name in enc.variables:
                    continue
                is_decl = (
                    entry.uri == target.def_uri
                    and target.def_range is not None
                    and tok.range == target.def_range
                )
                occurrences.append(
                    _Occurrence(
                        uri=entry.uri,
                        range=tok.range,
                        is_write=is_decl,
                        is_declaration=is_decl,
                    )
                )
            return

        if target.kind == "class_member" and target.target_class is not None:
            cls = target.target_class
            # 1. Declarations inside `classdef` itself
            if entry.uri == target.def_uri:
                for prop in cls.properties:
                    if prop.name == name:
                        occurrences.append(
                            _Occurrence(
                                uri=entry.uri,
                                range=prop.range,
                                is_write=True,
                                is_declaration=True,
                            )
                        )
                for method in cls.methods:
                    if method.name == name:
                        occurrences.append(
                            _Occurrence(
                                uri=entry.uri,
                                range=method.name_range,
                                is_write=True,
                                is_declaration=True,
                            )
                        )
            # 2. Dotted accesses `<var>.<name>` where `<var>` resolves to `cls`
            for i in range(len(tokens) - 2):
                t0, t1, t2 = tokens[i], tokens[i + 1], tokens[i + 2]
                if t0.kind != TokenKind.IDENT or t1.kind != TokenKind.DOT or t2.kind != TokenKind.IDENT:
                    continue
                if t2.text != name:
                    continue
                enc = parsed.enclosing_function(t0.range.start.line)
                resolved = _resolve_inferred_class(t0.text, enc, parsed, workspace)
                if resolved is not None and resolved[1].name == cls.name:
                    is_w = (t2.range.start.line, t2.range.start.character) in writes
                    occurrences.append(_Occurrence(uri=entry.uri, range=t2.range, is_write=is_w))
            return

        if target.kind == "struct_field" and target.member_owner_var is not None:
            if target.scope_entry is None or entry.uri != target.scope_entry.uri:
                return
            min_l = target.scope_fn.range.start.line if target.scope_fn else 0
            max_l = target.scope_fn.range.end.line if target.scope_fn else len(parsed.lines)
            for i in range(len(tokens) - 2):
                t0, t1, t2 = tokens[i], tokens[i + 1], tokens[i + 2]
                line = t0.range.start.line
                if line < min_l or line > max_l:
                    continue
                if (
                    t0.kind == TokenKind.IDENT
                    and t0.text == target.member_owner_var
                    and t1.kind == TokenKind.DOT
                    and t2.kind == TokenKind.IDENT
                    and t2.text == name
                ):
                    is_decl = target.def_range is not None and t2.range == target.def_range
                    is_w = (line, t2.range.start.character) in writes
                    occurrences.append(
                        _Occurrence(
                            uri=entry.uri,
                            range=t2.range,
                            is_write=is_w,
                            is_declaration=is_decl,
                        )
                    )

    entries = entries_override if entries_override is not None else workspace.all_entries()
    for entry in entries:
        _scan_entry(entry)
    return occurrences


async def provide_definition(
    uri: str,
    text: str,
    position: types.Position,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> types.Location | None:
    """Resolve Go-to-Definition for variables, functions, methods, properties, and files."""
    target = await _resolve_symbol(uri, text, position, workspace, introspector)
    if target is None or target.def_uri is None or target.def_range is None:
        return None
    return types.Location(uri=target.def_uri, range=_to_lsp_range(target.def_range))


async def provide_references(
    uri: str,
    text: str,
    position: types.Position,
    include_declaration: bool,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> list[types.Location]:
    """Find all scope-accurate references to the symbol under the cursor."""
    target = await _resolve_symbol(uri, text, position, workspace, introspector)
    if target is None or target.kind == "octave_file":
        return []
    occs = _collect_occurrences(target, workspace)
    return [
        types.Location(uri=occ.uri, range=_to_lsp_range(occ.range))
        for occ in occs
        if include_declaration or not occ.is_declaration
    ]


async def provide_document_highlights(
    uri: str,
    text: str,
    position: types.Position,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> list[types.DocumentHighlight]:
    """Return Read/Write highlights for the symbol in the active document."""
    target = await _resolve_symbol(uri, text, position, workspace, introspector)
    if target is None or target.kind == "octave_file":
        return []
    current_entry = workspace.get(uri)
    if current_entry is None:
        return []
    occs = _collect_occurrences(target, workspace, entries_override=[current_entry])
    return [
        types.DocumentHighlight(
            range=_to_lsp_range(occ.range),
            kind=types.DocumentHighlightKind.Write
            if occ.is_write
            else types.DocumentHighlightKind.Read,
        )
        for occ in occs
    ]


async def provide_prepare_rename(
    uri: str,
    text: str,
    position: types.Position,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> types.PrepareRenamePlaceholder | None:
    """Validate that the symbol at `position` can be safely renamed."""
    target = await _resolve_symbol(uri, text, position, workspace, introspector)
    if target is None or target.kind == "octave_file":
        return None
    return types.PrepareRenamePlaceholder(
        range=_to_lsp_range(target.word_range),
        placeholder=target.name,
    )


async def provide_rename(
    uri: str,
    text: str,
    position: types.Position,
    new_name: str,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> types.WorkspaceEdit | None:
    """Compute a scope-safe WorkspaceEdit renaming a user symbol across files."""
    if not _VALID_IDENT_RE.match(new_name) or new_name in _KEYWORDS:
        raise ValueError(f"Invalid Octave identifier '{new_name}'.")

    target = await _resolve_symbol(uri, text, position, workspace, introspector)
    if target is None or target.kind == "octave_file":
        return None

    occs = _collect_occurrences(target, workspace)
    if not occs:
        return None

    changes: dict[str, list[types.TextEdit]] = {}
    seen: set[tuple[str, int, int]] = set()
    for occ in occs:
        key = (occ.uri, occ.range.start.line, occ.range.start.character)
        if key in seen:
            continue
        seen.add(key)
        changes.setdefault(occ.uri, []).append(
            types.TextEdit(range=_to_lsp_range(occ.range), new_text=new_name)
        )

    # Sort edits in reverse order per file for safe sequential application
    for edits in changes.values():
        edits.sort(key=lambda e: (e.range.start.line, e.range.start.character), reverse=True)

    return types.WorkspaceEdit(changes=changes)
