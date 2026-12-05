"""Hover documentation provider backed by Octave help and workspace AST."""

from __future__ import annotations

import re

from lsprotocol import types

from octave_lsp.introspection import OctaveIntrospector
from octave_lsp.parser import (
    FunctionSymbol,
    Position,
    Range,
    word_at_position,
)
from octave_lsp.workspace import WorkspaceIndex


def _to_lsp_range(rng: Range) -> types.Range:
    return types.Range(
        start=types.Position(line=rng.start.line, character=rng.start.character),
        end=types.Position(line=rng.end.line, character=rng.end.character),
    )


def _format_user_function_hover(fn: FunctionSymbol, source_name: str | None) -> str:
    lines = [f"```octave\n{fn.signature_text}\n```"]
    if fn.doc_comment:
        lines.append(fn.doc_comment)
    if source_name:
        lines.append(f"*Defined in `{source_name}` (line {fn.range.start.line + 1})*")
    return "\n\n".join(lines)


async def provide_hover(
    uri: str,
    text: str,
    position: types.Position,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> types.Hover | None:
    """Return Markdown hover information for the symbol under the cursor."""
    entry = workspace.get(uri)
    parsed = entry.parse_result if entry is not None else workspace.open_document(uri, text).parse_result

    found = word_at_position(parsed.lines, position.line, position.character)
    if found is None:
        return None

    word, word_range = found
    lsp_range = _to_lsp_range(word_range)
    line_text = parsed.lines[position.line]

    # Check if hovering the member part of `base.word`
    before = line_text[: word_range.start.character]
    dot_match = re.search(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\.$", before)
    enclosing_fn = parsed.enclosing_function(position.line)

    if dot_match:
        base_expr = dot_match.group(1)
        root_name = base_expr.split(".")[0]
        # Check classdef property/method on inferred class or class name
        class_name: str | None = None
        if enclosing_fn and root_name in enclosing_fn.variables:
            class_name = enclosing_fn.variables[root_name].inferred_class
            if class_name is None and root_name == "obj":
                class_name = enclosing_fn.class_name
        elif root_name in parsed.script_variables:
            class_name = parsed.script_variables[root_name].inferred_class

        for cname in [c for c in (class_name, root_name) if c]:
            for _cls_entry, cls in workspace.find_class(cname):
                for prop in cls.properties:
                    if prop.name == word:
                        val = f" = {prop.default_value}" if prop.default_value else ""
                        md = f"```octave\n{cls.name}.{prop.name}{val}\n```\n\nProperty of `{cls.name}`"
                        if prop.doc_comment:
                            md += f"\n\n{prop.doc_comment}"
                        return types.Hover(
                            contents=types.MarkupContent(kind=types.MarkupKind.Markdown, value=md),
                            range=lsp_range,
                        )
                for method in cls.methods:
                    if method.name == word:
                        return types.Hover(
                            contents=types.MarkupContent(
                                kind=types.MarkupKind.Markdown,
                                value=_format_user_function_hover(method, cls.name),
                            ),
                            range=lsp_range,
                        )

        fields = set()
        if enclosing_fn:
            fields |= enclosing_fn.struct_fields.get(root_name, set())
        fields |= parsed.struct_fields.get(root_name, set())
        if word in fields:
            md = f"```octave\n{base_expr}.{word}\n```\n\nStructure field of `{base_expr}`."
            return types.Hover(
                contents=types.MarkupContent(kind=types.MarkupKind.Markdown, value=md),
                range=lsp_range,
            )

    # 1. Check local / enclosing function variable or parameter (only if not directly invoked as `word(...)` unless shadowed)
    after = line_text[word_range.end.character :].lstrip()
    is_call = after.startswith("(")

    local_var = None
    if enclosing_fn is not None:
        local_var = enclosing_fn.variables.get(word)
    if local_var is None:
        local_var = parsed.script_variables.get(word)

    # If the word IS the function name on its own `function ...` line, prefer function hover
    is_own_fn_decl = enclosing_fn is not None and enclosing_fn.name == word and (
        position.line == enclosing_fn.name_range.start.line
    )

    if local_var is not None and not is_own_fn_decl and not is_call:
        details = [f"```octave\n{word}\n```"]
        kind_desc = f"**{local_var.kind}** variable in `{local_var.scope_name}`"
        if local_var.inferred_class:
            kind_desc += f" (type: `{local_var.inferred_class}`)"
        kind_desc += f" — first declared at line {local_var.range.start.line + 1}"
        details.append(kind_desc)

        known_fields = (
            enclosing_fn.struct_fields.get(word, set())
            if enclosing_fn
            else parsed.struct_fields.get(word, set())
        )
        if known_fields:
            details.append(
                "**Known fields:** " + ", ".join(f"`{f}`" for f in sorted(known_fields))
            )
        return types.Hover(
            contents=types.MarkupContent(
                kind=types.MarkupKind.Markdown,
                value="\n\n".join(details),
            ),
            range=lsp_range,
        )

    # 2. User-defined function in current file or workspace
    ws_matches = workspace.find_function(word, current_uri=uri)
    if ws_matches:
        def_entry, fn = ws_matches[0]
        src_name = def_entry.path.name if def_entry.path else def_entry.uri
        return types.Hover(
            contents=types.MarkupContent(
                kind=types.MarkupKind.Markdown,
                value=_format_user_function_hover(fn, src_name),
            ),
            range=lsp_range,
        )

    # 3. User-defined classdef in workspace
    cls_matches = workspace.find_class(word)
    if cls_matches:
        cls_entry, cls = cls_matches[0]
        src_name = cls_entry.path.name if cls_entry.path else cls_entry.uri
        header = f"classdef {cls.name}"
        if cls.superclasses:
            header += " < " + " & ".join(cls.superclasses)
        parts = [f"```octave\n{header}\n```"]
        if cls.doc_comment:
            parts.append(cls.doc_comment)
        if cls.properties:
            parts.append(
                "**Properties:** " + ", ".join(f"`{p.name}`" for p in cls.properties)
            )
        if cls.methods:
            parts.append(
                "**Methods:** " + ", ".join(f"`{m.name}`" for m in cls.methods)
            )
        parts.append(f"*Defined in `{src_name}`*")
        return types.Hover(
            contents=types.MarkupContent(
                kind=types.MarkupKind.Markdown,
                value="\n\n".join(parts),
            ),
            range=lsp_range,
        )

    # 4. GNU Octave built-in / standard library / keyword documentation
    doc = await introspector.get_doc(word)
    if doc is not None and doc.markdown:
        which_info = await introspector.which(word)
        md = doc.markdown
        if which_info and which_info.file:
            md += f"\n\n*Octave {which_info.symbol_type or 'symbol'}: `{which_info.file}`*"
        return types.Hover(
            contents=types.MarkupContent(kind=types.MarkupKind.Markdown, value=md),
            range=lsp_range,
        )

    return None
