"""Context-aware code completion and signature help for GNU Octave."""

from __future__ import annotations

import logging
from pathlib import Path

from lsprotocol import types

from octave_lsp.introspection import OctaveIntrospector
from octave_lsp.parser import (
    ClassSymbol,
    FunctionSymbol,
    ParseResult,
    analyze_cursor_context,
)
from octave_lsp.workspace import WorkspaceIndex

logger = logging.getLogger(__name__)

_OCTAVE_SNIPPETS: tuple[tuple[str, str, str, str], ...] = (
    (
        "function",
        "function [${1:out}] = ${2:name}(${3:args})\n  ${0}\nendfunction",
        "Octave function block",
        "Define a GNU Octave function with `endfunction`.",
    ),
    (
        "for",
        "for ${1:i} = ${2:1:n}\n  ${0}\nendfor",
        "Octave for loop",
        "Loop over a range or matrix columns.",
    ),
    (
        "if",
        "if (${1:cond})\n  ${0}\nendif",
        "Octave if block",
        "Conditional statement block.",
    ),
    (
        "ifelse",
        "if (${1:cond})\n  ${2}\nelse\n  ${0}\nendif",
        "Octave if-else block",
        "Conditional if/else statement block.",
    ),
    (
        "while",
        "while (${1:cond})\n  ${0}\nendwhile",
        "Octave while loop",
        "Conditional loop block.",
    ),
    (
        "switch",
        "switch (${1:expr})\n  case ${2:val}\n    ${3}\n  otherwise\n    ${0}\nendswitch",
        "Octave switch block",
        "Multi-branch switch statement.",
    ),
    (
        "try",
        "try\n  ${1}\ncatch ${2:err}\n  ${0}\nend_try_catch",
        "Octave try-catch block",
        "Exception handling block.",
    ),
    (
        "unwind_protect",
        "unwind_protect\n  ${1}\nunwind_protect_cleanup\n  ${0}\nend_unwind_protect",
        "Octave unwind_protect block",
        "Guaranteed cleanup block.",
    ),
    (
        "classdef",
        "classdef ${1:ClassName}\n  properties\n    ${2:prop}\n  endproperties\n  methods\n    function obj = ${1:ClassName}(${3})\n      ${0}\n    endfunction\n  endmethods\nendclassdef",
        "Octave classdef block",
        "Object-oriented class definition.",
    ),
)


def _format_function_markdown(fn: FunctionSymbol, source_label: str | None = None) -> str:
    parts = [f"```octave\n{fn.signature_text}\n```"]
    if fn.doc_comment:
        parts.append(fn.doc_comment)
    if source_label:
        parts.append(f"*Defined in `{source_label}`*")
    return "\n\n".join(parts)


def _complete_file_paths(
    prefix: str, doc_path: Path | None, workspace: WorkspaceIndex
) -> list[types.CompletionItem]:
    """Provide filesystem completions relative to the active file or workspace root."""
    base_dirs: list[Path] = []
    if doc_path is not None and doc_path.parent.is_dir():
        base_dirs.append(doc_path.parent)
    for root in workspace.roots:
        if root not in base_dirs:
            base_dirs.append(root)
    if not base_dirs:
        return []

    raw_prefix = prefix.replace("\\", "/")
    if raw_prefix.startswith("/"):
        p = Path(raw_prefix)
        search_dir = p if raw_prefix.endswith("/") else p.parent
        name_prefix = "" if raw_prefix.endswith("/") else p.name
        dir_prefix = str(search_dir).rstrip("/") + "/"
        candidate_dirs = [search_dir] if search_dir.is_dir() else []
    else:
        rel_dir, _, name_prefix = raw_prefix.rpartition("/")
        dir_prefix = f"{rel_dir}/" if rel_dir else ""
        candidate_dirs = [
            (d / rel_dir) if rel_dir else d for d in base_dirs if ((d / rel_dir) if rel_dir else d).is_dir()
        ]

    items: list[types.CompletionItem] = []
    seen: set[str] = set()
    for directory in candidate_dirs:
        try:
            entries = sorted(directory.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") and not name_prefix.startswith("."):
                continue
            if name_prefix and not entry.name.lower().startswith(name_prefix.lower()):
                continue
            rel_label = f"{dir_prefix}{entry.name}" + ("/" if entry.is_dir() else "")
            if rel_label in seen:
                continue
            seen.add(rel_label)
            items.append(
                types.CompletionItem(
                    label=entry.name + ("/" if entry.is_dir() else ""),
                    kind=types.CompletionItemKind.Folder
                    if entry.is_dir()
                    else types.CompletionItemKind.File,
                    detail=str(entry),
                    insert_text=entry.name + ("/" if entry.is_dir() else ""),
                    filter_text=entry.name,
                    sort_text=f"0_{'0' if entry.is_dir() else '1'}_{entry.name.lower()}",
                )
            )
            if len(items) >= 100:
                return items
    return items


async def _complete_members(
    base_expr: str,
    prefix: str,
    parsed: ParseResult,
    enclosing_fn: FunctionSymbol | None,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> list[types.CompletionItem]:
    """Provide struct field, classdef property/method, and Octave object member completions."""
    items: list[types.CompletionItem] = []
    seen: set[str] = set()
    root_name = base_expr.split(".")[0]

    def _add(
        label: str,
        kind: types.CompletionItemKind,
        detail: str,
        doc: str = "",
        sort_prefix: str = "0",
    ) -> None:
        if prefix and not label.lower().startswith(prefix.lower()):
            return
        if label in seen:
            return
        seen.add(label)
        items.append(
            types.CompletionItem(
                label=label,
                kind=kind,
                detail=detail,
                documentation=types.MarkupContent(kind=types.MarkupKind.Markdown, value=doc)
                if doc
                else None,
                sort_text=f"{sort_prefix}_{label.lower()}",
            )
        )

    # 1. Struct fields recorded in enclosing function or document
    field_sources: list[set[str]] = []
    if enclosing_fn is not None:
        if root_name in enclosing_fn.struct_fields:
            field_sources.append(enclosing_fn.struct_fields[root_name])
        if base_expr in enclosing_fn.struct_fields:
            field_sources.append(enclosing_fn.struct_fields[base_expr])
    if root_name in parsed.struct_fields:
        field_sources.append(parsed.struct_fields[root_name])
    if base_expr in parsed.struct_fields:
        field_sources.append(parsed.struct_fields[base_expr])

    for fields in field_sources:
        for fname in sorted(fields):
            _add(
                fname,
                types.CompletionItemKind.Field,
                f"struct field of `{base_expr}`",
                sort_prefix="0",
            )

    # 2. Classdef properties/methods via variable inferred class or direct class name
    inferred_class: str | None = None
    if enclosing_fn is not None and root_name in enclosing_fn.variables:
        inferred_class = enclosing_fn.variables[root_name].inferred_class
        if inferred_class is None and root_name == "obj" and enclosing_fn.class_name:
            inferred_class = enclosing_fn.class_name
    elif root_name in parsed.script_variables:
        inferred_class = parsed.script_variables[root_name].inferred_class

    class_candidates: list[str] = []
    if inferred_class and inferred_class != "struct":
        class_candidates.append(inferred_class)
    if root_name not in class_candidates:
        class_candidates.append(root_name)

    for cls_name in class_candidates:
        for _entry, cls in workspace.find_class(cls_name):
            _collect_classdef_members(cls, _add)
        props, methods = await introspector.get_class_members(cls_name)
        for p in props:
            _add(p, types.CompletionItemKind.Property, f"property of `{cls_name}`", sort_prefix="1")
        for m in methods:
            _add(m, types.CompletionItemKind.Method, f"method of `{cls_name}`", sort_prefix="2")

    return items


def _collect_classdef_members(cls: ClassSymbol, add_fn) -> None:
    for prop in cls.properties:
        detail = f"{cls.name}.{prop.name}"
        if prop.default_value:
            detail += f" = {prop.default_value}"
        add_fn(prop.name, types.CompletionItemKind.Property, detail, prop.doc_comment, "0")
    for method in cls.methods:
        add_fn(
            method.name,
            types.CompletionItemKind.Method,
            method.signature_text,
            _format_function_markdown(method, cls.name),
            "1",
        )


async def provide_completions(
    uri: str,
    text: str,
    position: types.Position,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> types.CompletionList | None:
    """Compute context-aware GNU Octave completions for the cursor position."""
    entry = workspace.get(uri)
    parsed = entry.parse_result if entry is not None else None
    if parsed is None:
        entry = workspace.open_document(uri, text)
        parsed = entry.parse_result

    ctx = analyze_cursor_context(text, position.line, position.character)
    if ctx.kind == "comment":
        return None

    if ctx.kind == "file_path":
        file_items = _complete_file_paths(ctx.prefix, entry.path if entry else None, workspace)
        return types.CompletionList(is_incomplete=False, items=file_items)

    if ctx.kind == "string":
        return None

    enclosing_fn = parsed.enclosing_function(position.line)

    if ctx.kind == "member":
        member_items = await _complete_members(
            ctx.base_expr,
            ctx.prefix,
            parsed,
            enclosing_fn,
            workspace,
            introspector,
        )
        return types.CompletionList(is_incomplete=False, items=member_items)

    # General identifier / call-argument completion
    prefix = ctx.prefix
    prefix_lower = prefix.lower()
    items: list[types.CompletionItem] = []
    seen_labels: set[str] = set()

    def _matches(name: str) -> bool:
        return not prefix or name.lower().startswith(prefix_lower)

    # 0. Active call parameter hints (if calling a known function with named parameters)
    if ctx.call is not None:
        param_names = await _get_parameter_hints_for_call(
            ctx.call.func_name, uri, workspace, introspector
        )
        if ctx.call.active_param < len(param_names):
            active_param_name = param_names[ctx.call.active_param]
            if _matches(active_param_name) and active_param_name not in seen_labels:
                # Provide parameter suggestion only if it isn't already shadowed by a local variable
                pass

    # 1. Local scope variables (parameters, returns, locals, loop/catch, global/persistent)
    scope_vars = dict(parsed.script_variables)
    if enclosing_fn is not None:
        scope_vars.update(enclosing_fn.variables)

    for var_name, var in sorted(scope_vars.items()):
        if not _matches(var_name) or var_name in seen_labels:
            continue
        seen_labels.add(var_name)
        kind = (
            types.CompletionItemKind.Variable
            if var.kind != "param"
            else types.CompletionItemKind.TypeParameter
        )
        detail = f"{var.kind} variable ({var.scope_name})"
        if var.inferred_class:
            detail += f" : {var.inferred_class}"
        items.append(
            types.CompletionItem(
                label=var_name,
                kind=kind,
                detail=detail,
                sort_text=f"0_{var_name.lower()}",
            )
        )

    # 2. Functions in the current file (main + subfunctions + nested functions)
    for fn in parsed.all_functions():
        if not _matches(fn.name) or fn.name in seen_labels:
            continue
        seen_labels.add(fn.name)
        items.append(
            types.CompletionItem(
                label=fn.name,
                kind=types.CompletionItemKind.Method
                if fn.is_method
                else types.CompletionItemKind.Function,
                detail=fn.signature_text,
                documentation=types.MarkupContent(
                    kind=types.MarkupKind.Markdown,
                    value=_format_function_markdown(fn, entry.path.name if entry and entry.path else None),
                ),
                sort_text=f"1_{fn.name.lower()}",
            )
        )

    # 3. Workspace user-defined functions & classes
    for ws_entry, fn in workspace.workspace_functions(exclude_uri=uri):
        fn_label = ws_entry.path.stem if ws_entry.path else fn.name
        if not _matches(fn_label) or fn_label in seen_labels:
            continue
        seen_labels.add(fn_label)
        rel_name = ws_entry.path.name if ws_entry.path else ws_entry.uri
        items.append(
            types.CompletionItem(
                label=fn_label,
                kind=types.CompletionItemKind.Function,
                detail=fn.signature_text,
                documentation=types.MarkupContent(
                    kind=types.MarkupKind.Markdown,
                    value=_format_function_markdown(fn, rel_name),
                ),
                sort_text=f"2_{fn_label.lower()}",
            )
        )

    for ws_entry, cls in workspace.workspace_classes():
        if not _matches(cls.name) or cls.name in seen_labels:
            continue
        seen_labels.add(cls.name)
        rel_name = ws_entry.path.name if ws_entry.path else ws_entry.uri
        doc = f"```octave\nclassdef {cls.name}\n```"
        if cls.doc_comment:
            doc += f"\n\n{cls.doc_comment}"
        doc += f"\n\n*Defined in `{rel_name}`*"
        items.append(
            types.CompletionItem(
                label=cls.name,
                kind=types.CompletionItemKind.Class,
                detail=f"classdef {cls.name}",
                documentation=types.MarkupContent(kind=types.MarkupKind.Markdown, value=doc),
                sort_text=f"2_{cls.name.lower()}",
            )
        )

    # 4. Octave native catalog + live `completion_matches`
    catalog = await introspector.ensure_warmed()
    octave_names: list[str] = []
    if prefix:
        live_matches = await introspector.completion_matches(prefix)
        octave_names.extend(live_matches)
    for name in catalog.all_functions:
        if _matches(name):
            octave_names.append(name)

    for name in octave_names:
        if name in seen_labels or name in catalog.keywords:
            continue
        seen_labels.add(name)
        cached_doc = introspector.get_cached_doc(name)
        detail = (
            cached_doc.signatures[0].label
            if cached_doc and cached_doc.signatures
            else ("Octave built-in" if name in catalog.builtins else "Octave function")
        )
        doc_markup = (
            types.MarkupContent(kind=types.MarkupKind.Markdown, value=cached_doc.markdown)
            if cached_doc and cached_doc.markdown
            else None
        )
        items.append(
            types.CompletionItem(
                label=name,
                kind=types.CompletionItemKind.Function,
                detail=detail,
                documentation=doc_markup,
                sort_text=f"3_{name.lower()}",
                data={"octave_symbol": name},
            )
        )
        if len(items) >= 250:
            break

    # 5. Keywords & Octave snippets (only when not directly inside a function-call argument list)
    for kw in sorted(catalog.keywords):
        if not _matches(kw) or kw in seen_labels:
            continue
        seen_labels.add(kw)
        items.append(
            types.CompletionItem(
                label=kw,
                kind=types.CompletionItemKind.Keyword,
                detail="Octave keyword",
                sort_text=f"4_{kw.lower()}",
                data={"octave_symbol": kw},
            )
        )

    if ctx.call is None:
        for label, body, detail, doc in _OCTAVE_SNIPPETS:
            if not _matches(label):
                continue
            items.append(
                types.CompletionItem(
                    label=f"{label} (snippet)",
                    filter_text=label,
                    insert_text=body,
                    insert_text_format=types.InsertTextFormat.Snippet,
                    kind=types.CompletionItemKind.Snippet,
                    detail=detail,
                    documentation=types.MarkupContent(kind=types.MarkupKind.Markdown, value=doc),
                    sort_text=f"5_{label}",
                )
            )

    return types.CompletionList(is_incomplete=len(items) >= 250, items=items)


async def resolve_completion_item(
    item: types.CompletionItem,
    introspector: OctaveIntrospector,
) -> types.CompletionItem:
    """Resolve full Octave Markdown documentation for a selected completion item."""
    if item.documentation is not None:
        return item
    data = item.data if isinstance(item.data, dict) else {}
    sym_name = data.get("octave_symbol")
    if not isinstance(sym_name, str) or not sym_name:
        return item

    doc = await introspector.get_doc(sym_name)
    if doc is None:
        return item

    if doc.signatures:
        item.detail = doc.signatures[0].label
    if doc.markdown:
        item.documentation = types.MarkupContent(
            kind=types.MarkupKind.Markdown,
            value=doc.markdown,
        )
    return item


async def _get_parameter_hints_for_call(
    func_name: str,
    uri: str,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> list[str]:
    matches = workspace.find_function(func_name, current_uri=uri)
    if matches:
        return list(matches[0][1].params)
    doc = await introspector.get_doc(func_name)
    if doc and doc.signatures:
        return list(doc.signatures[0].parameters)
    return []


async def provide_signature_help(
    uri: str,
    text: str,
    position: types.Position,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> types.SignatureHelp | None:
    """Provide active function signatures and active parameter highlighting."""
    ctx = analyze_cursor_context(text, position.line, position.character)
    if ctx.call is None:
        return None

    func_name = ctx.call.func_name
    active_param = ctx.call.active_param
    signatures: list[types.SignatureInformation] = []

    # 1. User-defined functions in current file or workspace
    ws_matches = workspace.find_function(func_name, current_uri=uri)
    for entry, fn in ws_matches:
        params_info = [
            types.ParameterInformation(
                label=p,
                documentation=f"Default: `{fn.param_defaults[p]}`"
                if p in fn.param_defaults
                else None,
            )
            for p in fn.params
        ]
        signatures.append(
            types.SignatureInformation(
                label=fn.signature_text,
                documentation=types.MarkupContent(
                    kind=types.MarkupKind.Markdown,
                    value=fn.doc_comment or f"User function in `{entry.path.name if entry.path else entry.uri}`",
                ),
                parameters=params_info,
            )
        )

    # 2. Octave built-in / load-path signatures from Texinfo help
    if not signatures:
        doc = await introspector.get_doc(func_name)
        if doc and doc.signatures:
            for sig in doc.signatures:
                params_info = [types.ParameterInformation(label=p) for p in sig.parameters]
                signatures.append(
                    types.SignatureInformation(
                        label=sig.label,
                        documentation=types.MarkupContent(
                            kind=types.MarkupKind.Markdown,
                            value=doc.summary,
                        )
                        if doc.summary
                        else None,
                        parameters=params_info,
                    )
                )

    if not signatures:
        return None

    # Pick the overload whose parameter count best fits active_param
    best_sig_idx = 0
    for idx, sig in enumerate(signatures):
        p_count = len(sig.parameters or [])
        has_varargs = any("..." in str(p.label) or "varargin" in str(p.label) for p in (sig.parameters or []))
        if active_param < p_count or (has_varargs and p_count > 0):
            best_sig_idx = idx
            break

    chosen_params = signatures[best_sig_idx].parameters or []
    effective_param = active_param
    if chosen_params:
        last_label = str(chosen_params[-1].label)
        if ("..." in last_label or "varargin" in last_label) and effective_param >= len(chosen_params):
            effective_param = len(chosen_params) - 1

    return types.SignatureHelp(
        signatures=signatures,
        active_signature=best_sig_idx,
        active_parameter=effective_param,
    )
