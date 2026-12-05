"""Semantic tokens provider for GNU Octave."""

from __future__ import annotations

from lsprotocol import types

from octave_lsp.introspection import OctaveIntrospector
from octave_lsp.parser import _KEYWORDS, TokenKind
from octave_lsp.workspace import WorkspaceIndex

TOKEN_TYPES = [
    "keyword",    # 0
    "function",   # 1
    "method",     # 2
    "class",      # 3
    "parameter",  # 4
    "variable",   # 5
    "property",   # 6
    "comment",    # 7
    "string",     # 8
    "number",     # 9
    "operator",   # 10
]

TOKEN_MODIFIERS = [
    "declaration",     # bit 0 (1)
    "definition",      # bit 1 (2)
    "readonly",        # bit 2 (4)
    "defaultLibrary",  # bit 3 (8)
    "modification",    # bit 4 (16)
]

_TYPE_INDEX = {name: i for i, name in enumerate(TOKEN_TYPES)}
_MOD_BITS = {name: (1 << i) for i, name in enumerate(TOKEN_MODIFIERS)}

SEMANTIC_TOKENS_LEGEND = types.SemanticTokensLegend(
    token_types=TOKEN_TYPES,
    token_modifiers=TOKEN_MODIFIERS,
)


def provide_semantic_tokens(
    uri: str,
    text: str,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> types.SemanticTokens:
    """Encode full LSP semantic tokens for `uri` using parsed scopes and Octave catalog."""
    entry = workspace.get(uri)
    if entry is None:
        entry = workspace.open_document(uri, text)
    parsed = entry.parse_result

    tokens = parsed.tokens
    catalog = introspector.catalog
    local_func_names = {fn.name for fn in parsed.all_functions()}
    local_class_names = {cls.name for cls in parsed.classes}
    workspace_func_names = {
        (e.path.stem if e.path else fn.name) for e, fn in workspace.workspace_functions()
    } | {fn.name for _e, fn in workspace.workspace_functions()}
    workspace_class_names = {cls.name for _e, cls in workspace.workspace_classes()} | local_class_names

    raw_items: list[tuple[int, int, int, int, int]] = []

    for i, tok in enumerate(tokens):
        if tok.kind == TokenKind.NEWLINE:
            continue
        length = tok.range.end.character - tok.range.start.character
        if length <= 0:
            continue
        line = tok.range.start.line
        col = tok.range.start.character

        if tok.kind == TokenKind.COMMENT:
            raw_items.append((line, col, length, _TYPE_INDEX["comment"], 0))
            continue
        if tok.kind == TokenKind.STRING:
            raw_items.append((line, col, length, _TYPE_INDEX["string"], 0))
            continue
        if tok.kind == TokenKind.NUMBER:
            raw_items.append((line, col, length, _TYPE_INDEX["number"], 0))
            continue
        if tok.kind in (TokenKind.OPERATOR, TokenKind.EQUALS):
            raw_items.append((line, col, length, _TYPE_INDEX["operator"], 0))
            continue
        if tok.kind != TokenKind.IDENT:
            continue

        name = tok.text
        prev_tok = tokens[i - 1] if i > 0 else None
        next_tok = tokens[i + 1] if i + 1 < len(tokens) else None

        if name in _KEYWORDS:
            raw_items.append((line, col, length, _TYPE_INDEX["keyword"], 0))
            continue

        # Member access `base.member`
        if prev_tok is not None and prev_tok.kind == TokenKind.DOT:
            if next_tok is not None and next_tok.kind == TokenKind.LPAREN:
                raw_items.append((line, col, length, _TYPE_INDEX["method"], 0))
            else:
                raw_items.append((line, col, length, _TYPE_INDEX["property"], 0))
            continue

        enclosing_fn = parsed.enclosing_function(line)

        # Function declaration header name
        if enclosing_fn is not None and tok.range == enclosing_fn.name_range:
            t_idx = _TYPE_INDEX["method"] if enclosing_fn.is_method else _TYPE_INDEX["function"]
            raw_items.append(
                (line, col, length, t_idx, _MOD_BITS["declaration"] | _MOD_BITS["definition"])
            )
            continue

        # Class declaration header name
        if any(tok.range == cls.name_range for cls in parsed.classes):
            raw_items.append(
                (line, col, length, _TYPE_INDEX["class"], _MOD_BITS["declaration"] | _MOD_BITS["definition"])
            )
            continue

        # Class property declaration
        if any(any(tok.range == p.range for p in cls.properties) for cls in parsed.classes):
            raw_items.append((line, col, length, _TYPE_INDEX["property"], _MOD_BITS["declaration"]))
            continue

        # Check variable / parameter in enclosing function scope
        if enclosing_fn is not None and name in enclosing_fn.variables:
            var = enclosing_fn.variables[name]
            is_decl = tok.range == var.range
            mods = _MOD_BITS["declaration"] if is_decl else 0
            if var.kind == "param":
                raw_items.append((line, col, length, _TYPE_INDEX["parameter"], mods))
            else:
                if next_tok is not None and next_tok.kind == TokenKind.EQUALS:
                    mods |= _MOD_BITS["modification"]
                raw_items.append((line, col, length, _TYPE_INDEX["variable"], mods))
            continue

        # Classes
        if name in workspace_class_names:
            raw_items.append((line, col, length, _TYPE_INDEX["class"], 0))
            continue

        # Functions (local, workspace, or Octave built-in/stdlib)
        if name in local_func_names or name in workspace_func_names:
            raw_items.append((line, col, length, _TYPE_INDEX["function"], 0))
            continue

        if name in catalog.builtins or name in catalog.load_path_functions:
            raw_items.append(
                (line, col, length, _TYPE_INDEX["function"], _MOD_BITS["defaultLibrary"])
            )
            continue

        # Script variables or fallback identifier
        if name in parsed.script_variables:
            var = parsed.script_variables[name]
            mods = _MOD_BITS["declaration"] if tok.range == var.range else 0
            if next_tok is not None and next_tok.kind == TokenKind.EQUALS:
                mods |= _MOD_BITS["modification"]
            raw_items.append((line, col, length, _TYPE_INDEX["variable"], mods))
        elif next_tok is not None and next_tok.kind == TokenKind.LPAREN:
            raw_items.append((line, col, length, _TYPE_INDEX["function"], 0))
        else:
            raw_items.append((line, col, length, _TYPE_INDEX["variable"], 0))

    raw_items.sort(key=lambda item: (item[0], item[1]))

    data: list[int] = []
    prev_line = 0
    prev_col = 0
    for line, col, length, t_idx, mod_bits in raw_items:
        delta_line = line - prev_line
        delta_start = col if delta_line > 0 else col - prev_col
        data.extend((delta_line, delta_start, length, t_idx, mod_bits))
        prev_line = line
        prev_col = col

    return types.SemanticTokens(data=data)
