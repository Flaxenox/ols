"""Code folding provider for GNU Octave functions, classes, blocks, and comments."""

from __future__ import annotations

from lsprotocol import types

from octave_lsp.parser import Token, TokenKind, _split_logical_lines
from octave_lsp.workspace import WorkspaceIndex

_FOLD_OPENERS = frozenset(
    {
        "function",
        "classdef",
        "properties",
        "methods",
        "events",
        "enumeration",
        "if",
        "for",
        "parfor",
        "while",
        "switch",
        "try",
        "unwind_protect",
        "do",
    }
)

_FOLD_CLOSERS = frozenset(
    {
        "end",
        "endfunction",
        "endclassdef",
        "endproperties",
        "endmethods",
        "endevents",
        "endenumeration",
        "endif",
        "endfor",
        "endparfor",
        "endwhile",
        "endswitch",
        "end_try_catch",
        "end_unwind_protect",
        "until",
    }
)


def provide_folding_ranges(
    uri: str,
    text: str,
    workspace: WorkspaceIndex,
) -> list[types.FoldingRange]:
    """Compute folding ranges for blocks, functions, classes, brackets, and comments."""
    entry = workspace.get(uri)
    if entry is None:
        entry = workspace.open_document(uri, text)
    parsed = entry.parse_result

    ranges: list[types.FoldingRange] = []
    lines = parsed.lines

    # 1. Multiline comment blocks (block comments `%{...%}` and contiguous `%`/`#` runs)
    comment_run_start: int | None = None
    comment_run_end: int | None = None
    in_block_comment = False
    block_comment_start: int | None = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if in_block_comment:
            if stripped.startswith("%}") or stripped.startswith("#}"):
                if block_comment_start is not None and idx > block_comment_start:
                    ranges.append(
                        types.FoldingRange(
                            start_line=block_comment_start,
                            end_line=idx,
                            kind=types.FoldingRangeKind.Comment,
                        )
                    )
                in_block_comment = False
                block_comment_start = None
            continue

        if stripped.startswith("%{") or stripped.startswith("#{"):
            if comment_run_start is not None and comment_run_end is not None and comment_run_end > comment_run_start:
                ranges.append(
                    types.FoldingRange(
                        start_line=comment_run_start,
                        end_line=comment_run_end,
                        kind=types.FoldingRangeKind.Comment,
                    )
                )
            comment_run_start = None
            comment_run_end = None
            in_block_comment = True
            block_comment_start = idx
            continue

        if stripped.startswith("%") or stripped.startswith("#"):
            if comment_run_start is None:
                comment_run_start = idx
            comment_run_end = idx
        else:
            if comment_run_start is not None and comment_run_end is not None and comment_run_end > comment_run_start:
                ranges.append(
                    types.FoldingRange(
                        start_line=comment_run_start,
                        end_line=comment_run_end,
                        kind=types.FoldingRangeKind.Comment,
                    )
                )
            comment_run_start = None
            comment_run_end = None

    if comment_run_start is not None and comment_run_end is not None and comment_run_end > comment_run_start:
        ranges.append(
            types.FoldingRange(
                start_line=comment_run_start,
                end_line=comment_run_end,
                kind=types.FoldingRangeKind.Comment,
            )
        )

    # 2. Control-flow, function, and classdef blocks
    stmts = _split_logical_lines(parsed.tokens)
    block_stack: list[int] = []
    for stmt in stmts:
        if not stmt or stmt[0].kind != TokenKind.IDENT:
            continue
        head = stmt[0].text
        line = stmt[0].range.start.line

        # Ignore single-line blocks (`if cond; x = 1; end`)
        if head in _FOLD_OPENERS:
            has_inline_closer = any(
                t.kind == TokenKind.IDENT and t.text in _FOLD_CLOSERS and i > 0
                for i, t in enumerate(stmt)
                if stmt[i - 1].kind in (TokenKind.SEMICOLON, TokenKind.COMMA)
            )
            if not has_inline_closer:
                block_stack.append(line)
        elif head in _FOLD_CLOSERS and block_stack:
            start_l = block_stack.pop()
            if line > start_l:
                ranges.append(
                    types.FoldingRange(
                        start_line=start_l,
                        end_line=line,
                        kind=types.FoldingRangeKind.Region,
                    )
                )

    # Close standalone single-function `.m` file without explicit `endfunction`
    if len(block_stack) == 1 and parsed.functions and not parsed.classes:
        start_l = block_stack.pop()
        last_non_empty = len(lines) - 1
        while last_non_empty > start_l and not lines[last_non_empty].strip():
            last_non_empty -= 1
        if last_non_empty > start_l:
            ranges.append(
                types.FoldingRange(
                    start_line=start_l,
                    end_line=last_non_empty,
                    kind=types.FoldingRangeKind.Region,
                )
            )

    # 3. Multiline matrix `[...]` / cell `{...}` blocks
    bracket_stack: list[Token] = []
    for tok in parsed.tokens:
        if tok.kind in (TokenKind.LBRACKET, TokenKind.LBRACE):
            bracket_stack.append(tok)
        elif tok.kind in (TokenKind.RBRACKET, TokenKind.RBRACE) and bracket_stack:
            opener = bracket_stack.pop()
            if tok.range.start.line > opener.range.start.line:
                ranges.append(
                    types.FoldingRange(
                        start_line=opener.range.start.line,
                        end_line=tok.range.start.line,
                        kind=types.FoldingRangeKind.Region,
                    )
                )

    ranges.sort(key=lambda r: (r.start_line, r.end_line))
    return ranges
