"""Document and range formatter for GNU Octave / MATLAB source files."""

from __future__ import annotations

from lsprotocol import types

from octave_lsp.config import ServerConfig
from octave_lsp.parser import Token, TokenKind, tokenize_octave

_BLOCK_OPENERS = frozenset(
    {
        "if",
        "for",
        "parfor",
        "while",
        "switch",
        "try",
        "unwind_protect",
        "do",
        "function",
        "classdef",
        "properties",
        "methods",
        "events",
        "enumeration",
    }
)

_MID_CLAUSES = frozenset(
    {"elseif", "else", "case", "otherwise", "catch", "unwind_protect_cleanup"}
)

_BLOCK_CLOSERS = frozenset(
    {
        "end",
        "endif",
        "endfor",
        "endparfor",
        "endwhile",
        "endswitch",
        "end_try_catch",
        "end_unwind_protect",
        "endfunction",
        "endclassdef",
        "endproperties",
        "endmethods",
        "endevents",
        "endenumeration",
        "until",
    }
)

_BINARY_SPACED_OPS = frozenset(
    {"==", "~=", "!=", "<", ">", "<=", ">=", "&&", "||", "&", "|", "+=", "-=", "*=", "/=", "\\=", "^=", ".*=", "./=", ".^="}
)


def _line_tokens_by_line(tokens: list[Token], num_lines: int) -> list[list[Token]]:
    by_line: list[list[Token]] = [[] for _ in range(max(1, num_lines))]
    for tok in tokens:
        if tok.kind == TokenKind.NEWLINE:
            continue
        if tok.range.start.line < len(by_line):
            by_line[tok.range.start.line].append(tok)
    return by_line


def _is_command_line(line_toks: list[Token]) -> bool:
    """Detect Octave command syntax (`hold on`, `cd /path`, `pkg load signal`)."""
    if len(line_toks) < 2:
        return False
    first = line_toks[0]
    second = line_toks[1]
    if first.kind != TokenKind.IDENT:
        return False
    if first.text in _BLOCK_OPENERS or first.text in _MID_CLAUSES or first.text in _BLOCK_CLOSERS:
        return False
    if first.text in ("return", "break", "continue", "global", "persistent"):
        return False
    return second.kind == TokenKind.IDENT and all(
        t.kind not in (TokenKind.EQUALS, TokenKind.LPAREN) for t in line_toks[1:3]
    )


def _format_code_tokens_on_line(raw_line: str, line_toks: list[Token], bracket_depth_at_start: int) -> str:
    """Normalize spacing between tokens on a single line without altering strings or comments."""
    if not line_toks:
        return ""

    # Separate trailing comment token (not `...`? Actually treat `...` same as trailing comment)
    comment_tok: Token | None = None
    code_toks = line_toks
    if line_toks[-1].kind == TokenKind.COMMENT:
        comment_tok = line_toks[-1]
        code_toks = line_toks[:-1]

    if not code_toks:
        assert comment_tok is not None
        return comment_tok.text

    # Preserve command-style spacing verbatim (only collapse leading whitespace)
    if _is_command_line(code_toks):
        start_col = code_toks[0].range.start.character
        return raw_line[start_col:].rstrip()

    # For lines with normal expressions/statements, rebuild spacing safely while
    # keeping matrix/cell internals `[1 -2 3]` and unary signs untouched.
    out: list[str] = []
    depth = bracket_depth_at_start
    for i, tok in enumerate(code_toks):
        if i > 0:
            prev = code_toks[i - 1]
            # Preserve exact original whitespace when inside `[...]` / `{...}` to avoid
            # altering matrix element boundaries (`[1 -2]` vs `[1 - 2]`).
            if depth > 0:
                gap = raw_line[prev.range.end.character : tok.range.start.character]
                if gap:
                    out.append(" " if " " in gap or "\t" in gap else gap)
            else:
                prev_prev = code_toks[i - 2] if i >= 2 else None
                need_space = _needs_space_between(prev_prev, prev, tok)
                if need_space:
                    out.append(" ")

        out.append(tok.text)
        if tok.kind in (TokenKind.LBRACKET, TokenKind.LBRACE):
            depth += 1
        elif tok.kind in (TokenKind.RBRACKET, TokenKind.RBRACE):
            depth = max(0, depth - 1)

    code_str = "".join(out).rstrip()
    if comment_tok is not None:
        if code_str:
            # Preserve 2-space padding before inline comments (or 1 space before `...`)
            sep = " " if comment_tok.text.startswith("...") else "  "
            return f"{code_str}{sep}{comment_tok.text.rstrip()}"
        return comment_tok.text.rstrip()
    return code_str


def _is_unary_sign(prev_prev: Token | None, sign_tok: Token) -> bool:
    if sign_tok.text not in ("+", "-"):
        return False
    if prev_prev is None:
        return True
    if prev_prev.kind in (
        TokenKind.EQUALS,
        TokenKind.OPERATOR,
        TokenKind.LPAREN,
        TokenKind.LBRACKET,
        TokenKind.LBRACE,
        TokenKind.COMMA,
        TokenKind.SEMICOLON,
    ):
        return True
    return prev_prev.kind == TokenKind.IDENT and prev_prev.text in (
        "if",
        "elseif",
        "while",
        "until",
        "case",
        "return",
    )


def _needs_space_between(prev_prev: Token | None, prev: Token, cur: Token) -> bool:
    """Determine safe spacing between adjacent tokens at bracket depth 0."""
    if cur.kind in (TokenKind.COMMA, TokenKind.SEMICOLON, TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
        return False
    if prev.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE, TokenKind.DOT):
        return False
    if cur.kind == TokenKind.DOT:
        return False
    if prev.text in ("@", "++", "--") or cur.text in ("'", ".'", "++", "--"):
        return False
    if prev.kind == TokenKind.IDENT and cur.kind == TokenKind.LPAREN:
        # Space after control keywords (`if (x)`), no space on function calls (`sin(x)`)
        return prev.text in _BLOCK_OPENERS or prev.text in _MID_CLAUSES or prev.text == "until"
    if prev.kind == TokenKind.COMMA:
        return True
    if prev.kind == TokenKind.SEMICOLON:
        return True
    if prev.kind == TokenKind.EQUALS or cur.kind == TokenKind.EQUALS:
        return True
    if prev.text in _BINARY_SPACED_OPS or cur.text in _BINARY_SPACED_OPS:
        return True
    if prev.kind == TokenKind.IDENT and prev.text in _BLOCK_OPENERS | _MID_CLAUSES | {"global", "persistent", "return", "case"}:
        return True
    if prev.kind in (TokenKind.IDENT, TokenKind.NUMBER, TokenKind.STRING) and cur.kind in (
        TokenKind.IDENT,
        TokenKind.NUMBER,
        TokenKind.STRING,
    ):
        return True
    if prev.kind == TokenKind.RPAREN and cur.kind in (TokenKind.IDENT, TokenKind.LBRACE):
        return True
    if (
        prev.kind in (TokenKind.IDENT, TokenKind.NUMBER, TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE)
        or prev.text in ("'", ".'", "++", "--")
    ) and cur.text in ("+", "-", "*", "/", "\\", "^", ".*", "./", ".\\", ".^", "**"):
        return True
    if prev.text in ("+", "-", "*", "/", "\\", "^", ".*", "./", ".\\", ".^", "**"):
        return not _is_unary_sign(prev_prev, prev)
    return False


def _compute_formatted_lines(
    text: str,
    indent_unit: str,
) -> list[str]:
    """Compute formatted lines for the full document while preserving syntax and comments."""
    raw_lines = text.splitlines()
    if not raw_lines:
        return []

    tokens = tokenize_octave(text)
    by_line = _line_tokens_by_line(tokens, len(raw_lines))

    formatted: list[str] = []
    block_depth = 0
    bracket_depth = 0
    in_block_comment = False
    prev_was_continuation = False
    consecutive_blanks = 0

    for idx, raw_line in enumerate(raw_lines):
        line_toks = by_line[idx]
        stripped = raw_line.strip()

        if not stripped:
            consecutive_blanks += 1
            if consecutive_blanks <= 1:
                formatted.append("")
            continue
        consecutive_blanks = 0

        # Block comment lines (`%{ ... %}` / `#{ ... #}`)
        if in_block_comment:
            if stripped.startswith("%}") or stripped.startswith("#}"):
                formatted.append(f"{indent_unit * block_depth}{stripped}")
                in_block_comment = False
            else:
                formatted.append(raw_line.rstrip())
            continue

        if stripped.startswith("%{") or stripped.startswith("#{"):
            in_block_comment = True
            formatted.append(f"{indent_unit * block_depth}{stripped}")
            continue

        code_toks = [t for t in line_toks if t.kind != TokenKind.COMMENT]
        ends_with_cont = bool(line_toks and line_toks[-1].kind == TokenKind.COMMENT and line_toks[-1].text.startswith("..."))

        # Determine block opener/closer transitions on this line
        opens_on_line = 0
        closes_before_line = 0
        closes_after_line = 0
        is_mid_clause = False

        if code_toks:
            first = code_toks[0]
            if first.kind == TokenKind.IDENT:
                if first.text in _MID_CLAUSES:
                    is_mid_clause = True
                elif first.text in _BLOCK_CLOSERS:
                    closes_before_line += 1
                elif first.text in _BLOCK_OPENERS:
                    opens_on_line += 1

            # Check for single-line opener+closer (`if cond, x = 1; end`) at bracket depth 0
            # Scan statements on the same line separated by `;` or `,`
            d = bracket_depth
            for i, tok in enumerate(code_toks):
                if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                    d += 1
                elif tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                    d = max(0, d - 1)
                elif i > 0 and d == 0 and tok.kind == TokenKind.IDENT:
                    prev_t = code_toks[i - 1]
                    if prev_t.kind in (TokenKind.SEMICOLON, TokenKind.COMMA):
                        if tok.text in _BLOCK_OPENERS:
                            opens_on_line += 1
                        elif tok.text in _BLOCK_CLOSERS:
                            closes_after_line += 1

        # Dedent before emitting if line starts with closer or mid-clause
        if is_mid_clause:
            line_block_indent = max(0, block_depth - 1)
        elif closes_before_line > 0:
            block_depth = max(0, block_depth - closes_before_line)
            line_block_indent = block_depth
        else:
            line_block_indent = block_depth

        # Check leading closing brackets `]`, `}`, `)` on this line
        leading_closes = 0
        for tok in code_toks:
            if tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                leading_closes += 1
            else:
                break
        line_bracket_indent = max(0, bracket_depth - leading_closes)

        cont_indent = 1 if prev_was_continuation else 0
        total_indent = indent_unit * (line_block_indent + line_bracket_indent + cont_indent)

        content = _format_code_tokens_on_line(raw_line, line_toks, bracket_depth)
        formatted.append(f"{total_indent}{content}".rstrip())

        # Update bracket & block depths for subsequent lines
        for tok in code_toks:
            if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                bracket_depth += 1
            elif tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                bracket_depth = max(0, bracket_depth - 1)

        block_depth = max(0, block_depth + opens_on_line - closes_after_line)
        prev_was_continuation = ends_with_cont

    return formatted


def _indent_unit(options: types.FormattingOptions | None, config: ServerConfig) -> str:
    tab_size = options.tab_size if options and options.tab_size > 0 else config.indent_size
    insert_spaces = options.insert_spaces if options is not None else config.insert_spaces
    return (" " * tab_size) if insert_spaces else "\t"


def format_document(
    text: str,
    options: types.FormattingOptions | None,
    config: ServerConfig,
) -> list[types.TextEdit]:
    """Format an entire Octave document and return a single TextEdit if changed."""
    if not text:
        return []
    indent_unit = _indent_unit(options, config)
    formatted_lines = _compute_formatted_lines(text, indent_unit)
    new_text = "\n".join(formatted_lines)
    if text.endswith("\n") or (options and options.insert_final_newline):
        if not new_text.endswith("\n"):
            new_text += "\n"

    if new_text == text:
        return []

    raw_lines = text.splitlines()
    last_line = max(0, len(raw_lines) - 1)
    end_char = len(raw_lines[-1]) if raw_lines else 0
    if text.endswith("\n"):
        end_pos = types.Position(line=len(raw_lines), character=0)
    else:
        end_pos = types.Position(line=last_line, character=end_char)

    return [
        types.TextEdit(
            range=types.Range(start=types.Position(line=0, character=0), end=end_pos),
            new_text=new_text,
        )
    ]


def format_range(
    text: str,
    target_range: types.Range,
    options: types.FormattingOptions | None,
    config: ServerConfig,
) -> list[types.TextEdit]:
    """Format only the lines overlapping `target_range`, preserving surrounding indentation context."""
    raw_lines = text.splitlines()
    if not raw_lines:
        return []

    start_line = max(0, target_range.start.line)
    end_line = min(len(raw_lines) - 1, target_range.end.line)
    if target_range.end.character == 0 and end_line > start_line:
        end_line -= 1
    if start_line > end_line:
        return []

    indent_unit = _indent_unit(options, config)
    # Compute full formatted lines cleanly so block/bracket depth at `start_line` is exact,
    # while mapping non-collapsed blank lines accurately: actually emit line-level edits
    # without collapsing blank lines outside range!
    formatted_lines = _compute_formatted_lines_preserve_blanks(text, indent_unit)

    edits: list[types.TextEdit] = []
    for ln in range(start_line, end_line + 1):
        if ln < len(formatted_lines) and formatted_lines[ln] != raw_lines[ln]:
            edits.append(
                types.TextEdit(
                    range=types.Range(
                        start=types.Position(line=ln, character=0),
                        end=types.Position(line=ln, character=len(raw_lines[ln])),
                    ),
                    new_text=formatted_lines[ln],
                )
            )
    return edits


def _compute_formatted_lines_preserve_blanks(text: str, indent_unit: str) -> list[str]:
    """1-to-1 line formatter preserving exact line count for range formatting."""
    raw_lines = text.splitlines()
    tokens = tokenize_octave(text)
    by_line = _line_tokens_by_line(tokens, len(raw_lines))

    formatted: list[str] = []
    block_depth = 0
    bracket_depth = 0
    in_block_comment = False
    prev_was_continuation = False

    for idx, raw_line in enumerate(raw_lines):
        line_toks = by_line[idx]
        stripped = raw_line.strip()
        if not stripped:
            formatted.append("")
            continue
        if in_block_comment:
            if stripped.startswith("%}") or stripped.startswith("#}"):
                formatted.append(f"{indent_unit * block_depth}{stripped}")
                in_block_comment = False
            else:
                formatted.append(raw_line.rstrip())
            continue
        if stripped.startswith("%{") or stripped.startswith("#{"):
            in_block_comment = True
            formatted.append(f"{indent_unit * block_depth}{stripped}")
            continue

        code_toks = [t for t in line_toks if t.kind != TokenKind.COMMENT]
        ends_with_cont = bool(line_toks and line_toks[-1].kind == TokenKind.COMMENT and line_toks[-1].text.startswith("..."))
        opens_on_line = 0
        closes_before_line = 0
        closes_after_line = 0
        is_mid_clause = False

        if code_toks:
            first = code_toks[0]
            if first.kind == TokenKind.IDENT:
                if first.text in _MID_CLAUSES:
                    is_mid_clause = True
                elif first.text in _BLOCK_CLOSERS:
                    closes_before_line += 1
                elif first.text in _BLOCK_OPENERS:
                    opens_on_line += 1
            d = bracket_depth
            for i, tok in enumerate(code_toks):
                if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                    d += 1
                elif tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                    d = max(0, d - 1)
                elif i > 0 and d == 0 and tok.kind == TokenKind.IDENT:
                    if code_toks[i - 1].kind in (TokenKind.SEMICOLON, TokenKind.COMMA):
                        if tok.text in _BLOCK_OPENERS:
                            opens_on_line += 1
                        elif tok.text in _BLOCK_CLOSERS:
                            closes_after_line += 1

        if is_mid_clause:
            line_block_indent = max(0, block_depth - 1)
        elif closes_before_line > 0:
            block_depth = max(0, block_depth - closes_before_line)
            line_block_indent = block_depth
        else:
            line_block_indent = block_depth

        leading_closes = 0
        for tok in code_toks:
            if tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                leading_closes += 1
            else:
                break
        line_bracket_indent = max(0, bracket_depth - leading_closes)
        cont_indent = 1 if prev_was_continuation else 0
        total_indent = indent_unit * (line_block_indent + line_bracket_indent + cont_indent)
        content = _format_code_tokens_on_line(raw_line, line_toks, bracket_depth)
        formatted.append(f"{total_indent}{content}".rstrip())

        for tok in code_toks:
            if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                bracket_depth += 1
            elif tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                bracket_depth = max(0, bracket_depth - 1)
        block_depth = max(0, block_depth + opens_on_line - closes_after_line)
        prev_was_continuation = ends_with_cont

    return formatted
