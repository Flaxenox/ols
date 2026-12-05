"""Document symbols and workspace symbols providers for GNU Octave."""

from __future__ import annotations

from lsprotocol import types

from octave_lsp.parser import ClassSymbol, FunctionSymbol, Range
from octave_lsp.workspace import WorkspaceIndex


def _to_lsp_range(rng: Range) -> types.Range:
    return types.Range(
        start=types.Position(line=rng.start.line, character=rng.start.character),
        end=types.Position(line=rng.end.line, character=rng.end.character),
    )


def _function_to_document_symbol(fn: FunctionSymbol) -> types.DocumentSymbol:
    children: list[types.DocumentSymbol] = []
    for var in fn.variables.values():
        if var.kind in ("param", "return", "local", "global", "persistent"):
            children.append(
                types.DocumentSymbol(
                    name=var.name,
                    detail=var.kind,
                    kind=types.SymbolKind.Variable,
                    range=_to_lsp_range(var.range),
                    selection_range=_to_lsp_range(var.range),
                )
            )
    for nested in fn.nested_functions:
        children.append(_function_to_document_symbol(nested))

    return types.DocumentSymbol(
        name=fn.name,
        detail=fn.signature_text,
        kind=types.SymbolKind.Method if fn.is_method else types.SymbolKind.Function,
        range=_to_lsp_range(fn.range),
        selection_range=_to_lsp_range(fn.name_range),
        children=children or None,
    )


def _class_to_document_symbol(cls: ClassSymbol) -> types.DocumentSymbol:
    children: list[types.DocumentSymbol] = []
    for prop in cls.properties:
        children.append(
            types.DocumentSymbol(
                name=prop.name,
                detail=f"= {prop.default_value}" if prop.default_value else "property",
                kind=types.SymbolKind.Property,
                range=_to_lsp_range(prop.range),
                selection_range=_to_lsp_range(prop.range),
            )
        )
    for method in cls.methods:
        children.append(_function_to_document_symbol(method))

    return types.DocumentSymbol(
        name=cls.name,
        detail="classdef",
        kind=types.SymbolKind.Class,
        range=_to_lsp_range(cls.range),
        selection_range=_to_lsp_range(cls.name_range),
        children=children or None,
    )


def provide_document_symbols(
    uri: str, text: str, workspace: WorkspaceIndex
) -> list[types.DocumentSymbol]:
    """Return hierarchical DocumentSymbols for the given Octave file."""
    entry = workspace.get(uri)
    parsed = entry.parse_result if entry is not None else workspace.open_document(uri, text).parse_result

    symbols: list[types.DocumentSymbol] = []
    for cls in parsed.classes:
        symbols.append(_class_to_document_symbol(cls))
    for fn in parsed.functions:
        symbols.append(_function_to_document_symbol(fn))
    for var in parsed.script_variables.values():
        symbols.append(
            types.DocumentSymbol(
                name=var.name,
                detail=var.kind,
                kind=types.SymbolKind.Variable,
                range=_to_lsp_range(var.range),
                selection_range=_to_lsp_range(var.range),
            )
        )
    return symbols


def provide_workspace_symbols(
    query: str, workspace: WorkspaceIndex
) -> list[types.WorkspaceSymbol]:
    """Search symbols across all indexed `.m` files in the workspace."""
    q = query.strip().lower()
    results: list[types.WorkspaceSymbol] = []

    def _matches(name: str) -> bool:
        return not q or q in name.lower()

    for entry in workspace.all_entries():
        container = entry.path.name if entry.path else None
        parsed = entry.parse_result

        for cls in parsed.classes:
            if _matches(cls.name):
                results.append(
                    types.WorkspaceSymbol(
                        name=cls.name,
                        kind=types.SymbolKind.Class,
                        location=types.Location(uri=entry.uri, range=_to_lsp_range(cls.name_range)),
                        container_name=container,
                    )
                )
            for prop in cls.properties:
                if _matches(prop.name):
                    results.append(
                        types.WorkspaceSymbol(
                            name=prop.name,
                            kind=types.SymbolKind.Property,
                            location=types.Location(uri=entry.uri, range=_to_lsp_range(prop.range)),
                            container_name=cls.name,
                        )
                    )
            for method in cls.methods:
                if _matches(method.name):
                    results.append(
                        types.WorkspaceSymbol(
                            name=method.name,
                            kind=types.SymbolKind.Method,
                            location=types.Location(
                                uri=entry.uri, range=_to_lsp_range(method.name_range)
                            ),
                            container_name=cls.name,
                        )
                    )

        for fn in parsed.all_functions():
            if fn.is_method:
                continue
            if _matches(fn.name):
                results.append(
                    types.WorkspaceSymbol(
                        name=fn.name,
                        kind=types.SymbolKind.Function,
                        location=types.Location(uri=entry.uri, range=_to_lsp_range(fn.name_range)),
                        container_name=container,
                    )
                )

        for var in parsed.script_variables.values():
            if _matches(var.name):
                results.append(
                    types.WorkspaceSymbol(
                        name=var.name,
                        kind=types.SymbolKind.Variable,
                        location=types.Location(uri=entry.uri, range=_to_lsp_range(var.range)),
                        container_name=container,
                    )
                )

    return results
