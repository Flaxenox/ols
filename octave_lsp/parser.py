"""Octave-native lexer, structural parser, and cursor-context analyzer.

Pure-Python, zero-execution static analysis supporting both GNU Octave syntax
extensions (# comments, double-quoted strings, endif/endfor/endfunction,
unwind_protect, default parameter values, ++/--/+=) and MATLAB syntax.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum, auto


class TokenKind(Enum):
    IDENT = auto()
    NUMBER = auto()
    STRING = auto()
    COMMENT = auto()
    OPERATOR = auto()
    LPAREN = auto()
    RPAREN = auto()
    LBRACKET = auto()
    RBRACKET = auto()
    LBRACE = auto()
    RBRACE = auto()
    DOT = auto()
    COMMA = auto()
    SEMICOLON = auto()
    EQUALS = auto()
    NEWLINE = auto()


@dataclass(frozen=True, slots=True)
class Position:
    """0-based line and UTF-16/character column matching LSP Position."""

    line: int
    character: int


@dataclass(frozen=True, slots=True)
class Range:
    """0-based inclusive-start, exclusive-end range."""

    start: Position
    end: Position


@dataclass(frozen=True, slots=True)
class Token:
    kind: TokenKind
    text: str
    range: Range


@dataclass(slots=True)
class VariableSymbol:
    name: str
    kind: str  # "param", "return", "local", "global", "persistent", "loop", "catch"
    range: Range
    scope_name: str
    inferred_class: str | None = None


@dataclass(slots=True)
class PropertySymbol:
    name: str
    range: Range
    default_value: str | None = None
    doc_comment: str = ""


@dataclass(slots=True)
class FunctionSymbol:
    name: str
    range: Range
    name_range: Range
    params: list[str] = field(default_factory=list)
    param_defaults: dict[str, str] = field(default_factory=dict)
    returns: list[str] = field(default_factory=list)
    doc_comment: str = ""
    variables: dict[str, VariableSymbol] = field(default_factory=dict)
    struct_fields: dict[str, set[str]] = field(default_factory=dict)
    nested_functions: list[FunctionSymbol] = field(default_factory=list)
    is_method: bool = False
    class_name: str | None = None

    @property
    def signature_text(self) -> str:
        params_parts = [
            f"{p} = {self.param_defaults[p]}" if p in self.param_defaults else p
            for p in self.params
        ]
        params_str = ", ".join(params_parts)
        if not self.returns:
            return f"{self.name}({params_str})"
        if len(self.returns) == 1:
            return f"{self.returns[0]} = {self.name}({params_str})"
        return f"[{', '.join(self.returns)}] = {self.name}({params_str})"


@dataclass(slots=True)
class ClassSymbol:
    name: str
    range: Range
    name_range: Range
    superclasses: list[str] = field(default_factory=list)
    properties: list[PropertySymbol] = field(default_factory=list)
    methods: list[FunctionSymbol] = field(default_factory=list)
    doc_comment: str = ""


@dataclass(slots=True)
class ParseResult:
    functions: list[FunctionSymbol] = field(default_factory=list)
    classes: list[ClassSymbol] = field(default_factory=list)
    script_variables: dict[str, VariableSymbol] = field(default_factory=dict)
    struct_fields: dict[str, set[str]] = field(default_factory=dict)
    comments: list[Token] = field(default_factory=list)
    tokens: list[Token] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)

    def all_functions(self) -> list[FunctionSymbol]:
        """Return all top-level, nested, and class method functions."""
        out: list[FunctionSymbol] = []

        def _collect(fn: FunctionSymbol) -> None:
            out.append(fn)
            for child in fn.nested_functions:
                _collect(child)

        for fn in self.functions:
            _collect(fn)
        for cls in self.classes:
            for method in cls.methods:
                _collect(method)
        return out

    def enclosing_function(self, line: int) -> FunctionSymbol | None:
        """Return the innermost FunctionSymbol enclosing 0-based `line`."""
        best: FunctionSymbol | None = None
        for fn in self.all_functions():
            if fn.range.start.line <= line <= fn.range.end.line:
                if best is None or (
                    fn.range.start.line >= best.range.start.line
                    and fn.range.end.line <= best.range.end.line
                ):
                    best = fn
        return best


@dataclass(slots=True)
class CallContext:
    func_name: str
    active_param: int
    open_paren: Position


@dataclass(slots=True)
class CursorContext:
    kind: str  # "comment", "string", "file_path", "member", "command_arg", "identifier"
    prefix: str = ""
    base_expr: str = ""
    command_name: str = ""
    call: CallContext | None = None
    in_string: bool = False
    in_comment: bool = False


_KEYWORDS = frozenset(
    {
        "__FILE__",
        "__LINE__",
        "break",
        "case",
        "catch",
        "classdef",
        "continue",
        "do",
        "else",
        "elseif",
        "end",
        "end_try_catch",
        "end_unwind_protect",
        "endclassdef",
        "endenumeration",
        "endevents",
        "endfor",
        "endfunction",
        "endif",
        "endmethods",
        "endparfor",
        "endproperties",
        "endswitch",
        "endwhile",
        "enumeration",
        "events",
        "for",
        "function",
        "global",
        "if",
        "methods",
        "otherwise",
        "parfor",
        "persistent",
        "properties",
        "return",
        "switch",
        "try",
        "until",
        "unwind_protect",
        "unwind_protect_cleanup",
        "while",
    }
)

_BLOCK_OPENERS = frozenset(
    {
        "if",
        "for",
        "parfor",
        "while",
        "switch",
        "try",
        "unwind_protect",
        "function",
        "classdef",
        "properties",
        "methods",
        "events",
        "enumeration",
    }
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
    }
)

FILE_PATH_FUNCTIONS = frozenset(
    {
        "addpath",
        "cd",
        "csvread",
        "csvwrite",
        "dir",
        "dlmread",
        "dlmwrite",
        "edit",
        "exist",
        "fileread",
        "fopen",
        "importdata",
        "imread",
        "imwrite",
        "load",
        "ls",
        "mkdir",
        "open",
        "readmatrix",
        "readtable",
        "rmdir",
        "run",
        "save",
        "source",
        "type",
        "what",
        "which",
        "writematrix",
    }
)

_THREE_CHAR_OPS = frozenset({".*=", "./=", ".^=", "**="})
_TWO_CHAR_OPS = frozenset(
    {
        "==",
        "~=",
        "!=",
        "<=",
        ">=",
        "&&",
        "||",
        "++",
        "--",
        "+=",
        "-=",
        "*=",
        "/=",
        "\\=",
        "^=",
        ".+",
        ".-",
        ".*",
        "./",
        ".\\",
        ".^",
        ".'",
        "**",
    }
)
_TRANSPOSE_PREV_KINDS = frozenset(
    {
        TokenKind.IDENT,
        TokenKind.NUMBER,
        TokenKind.RPAREN,
        TokenKind.RBRACKET,
        TokenKind.RBRACE,
    }
)


def tokenize_octave(text: str) -> list[Token]:
    """Tokenize GNU Octave / MATLAB source text with 0-based LSP line/col positions."""
    tokens: list[Token] = []
    lines = text.splitlines()
    in_block_comment = False

    for line_idx, line in enumerate(lines):
        n = len(line)
        col = 0
        prev_significant: Token | None = None

        while col < n:
            ch = line[col]

            if in_block_comment:
                stripped = line[col:].lstrip()
                if stripped.startswith("%}") or stripped.startswith("#}"):
                    end_pos = col + len(line[col:])
                    tok = Token(
                        TokenKind.COMMENT,
                        line[col:end_pos],
                        Range(Position(line_idx, col), Position(line_idx, end_pos)),
                    )
                    tokens.append(tok)
                    in_block_comment = False
                    break
                tok = Token(
                    TokenKind.COMMENT,
                    line[col:],
                    Range(Position(line_idx, col), Position(line_idx, n)),
                )
                tokens.append(tok)
                break

            if ch in " \t":
                col += 1
                continue

            # Line continuation '...' outside strings/comments
            if line.startswith("...", col):
                tok = Token(
                    TokenKind.COMMENT,
                    line[col:],
                    Range(Position(line_idx, col), Position(line_idx, n)),
                )
                tokens.append(tok)
                break

            # Block comment start %{ or #{
            if (line.startswith("%{", col) or line.startswith("#{", col)) and line[:col].strip() == "":
                in_block_comment = True
                tok = Token(
                    TokenKind.COMMENT,
                    line[col:],
                    Range(Position(line_idx, col), Position(line_idx, n)),
                )
                tokens.append(tok)
                break

            # Single-line comments (% or #)
            if ch in ("%#"):
                tok = Token(
                    TokenKind.COMMENT,
                    line[col:],
                    Range(Position(line_idx, col), Position(line_idx, n)),
                )
                tokens.append(tok)
                break

            # Double-quoted string (Octave/MATLAB)
            if ch == '"':
                start = col
                col += 1
                while col < n:
                    c = line[col]
                    if c == "\\":
                        col += 2
                        continue
                    if c == '"':
                        col += 1
                        break
                    col += 1
                tok = Token(
                    TokenKind.STRING,
                    line[start:col],
                    Range(Position(line_idx, start), Position(line_idx, col)),
                )
                tokens.append(tok)
                prev_significant = tok
                continue

            # Single-quoted string OR transpose operator (')
            if ch == "'":
                is_transpose = prev_significant is not None and (
                    prev_significant.kind in _TRANSPOSE_PREV_KINDS
                    or prev_significant.text in ("'", ".'")
                )
                if is_transpose:
                    tok = Token(
                        TokenKind.OPERATOR,
                        "'",
                        Range(Position(line_idx, col), Position(line_idx, col + 1)),
                    )
                    tokens.append(tok)
                    prev_significant = tok
                    col += 1
                    continue

                start = col
                col += 1
                while col < n:
                    if line[col] == "'":
                        if col + 1 < n and line[col + 1] == "'":
                            col += 2
                            continue
                        col += 1
                        break
                    col += 1
                tok = Token(
                    TokenKind.STRING,
                    line[start:col],
                    Range(Position(line_idx, start), Position(line_idx, col)),
                )
                tokens.append(tok)
                prev_significant = tok
                continue

            # Identifiers
            if ch.isalpha() or ch == "_":
                start = col
                col += 1
                while col < n and (line[col].isalnum() or line[col] == "_"):
                    col += 1
                tok = Token(
                    TokenKind.IDENT,
                    line[start:col],
                    Range(Position(line_idx, start), Position(line_idx, col)),
                )
                tokens.append(tok)
                prev_significant = tok
                continue

            # Numbers (including .5)
            if ch.isdigit() or (ch == "." and col + 1 < n and line[col + 1].isdigit()):
                start = col
                if line[col : col + 2].lower() in ("0x", "0b"):
                    col += 2
                    while col < n and (line[col].isalnum() or line[col] == "_"):
                        col += 1
                else:
                    while col < n and (line[col].isdigit() or line[col] == "_"):
                        col += 1
                    if col < n and line[col] == "." and not line.startswith("..", col):
                        # Avoid eating 1./2 or 1.*2 elementwise operators
                        if col + 1 >= n or line[col + 1] not in "+-*/\\^'":
                            col += 1
                            while col < n and (line[col].isdigit() or line[col] == "_"):
                                col += 1
                    if col < n and line[col] in "eEdD":
                        exp_end = col + 1
                        if exp_end < n and line[exp_end] in "+-":
                            exp_end += 1
                        if exp_end < n and line[exp_end].isdigit():
                            col = exp_end
                            while col < n and (line[col].isdigit() or line[col] == "_"):
                                col += 1
                    if col < n and line[col] in "ij":
                        col += 1
                tok = Token(
                    TokenKind.NUMBER,
                    line[start:col],
                    Range(Position(line_idx, start), Position(line_idx, col)),
                )
                tokens.append(tok)
                prev_significant = tok
                continue

            # Three-char and two-char operators
            three = line[col : col + 3]
            if three in _THREE_CHAR_OPS:
                tok = Token(
                    TokenKind.OPERATOR,
                    three,
                    Range(Position(line_idx, col), Position(line_idx, col + 3)),
                )
                tokens.append(tok)
                prev_significant = tok
                col += 3
                continue

            two = line[col : col + 2]
            if two in _TWO_CHAR_OPS:
                tok = Token(
                    TokenKind.OPERATOR,
                    two,
                    Range(Position(line_idx, col), Position(line_idx, col + 2)),
                )
                tokens.append(tok)
                prev_significant = tok
                col += 2
                continue

            # Single-char punctuation / delimiters
            single_map = {
                "(": TokenKind.LPAREN,
                ")": TokenKind.RPAREN,
                "[": TokenKind.LBRACKET,
                "]": TokenKind.RBRACKET,
                "{": TokenKind.LBRACE,
                "}": TokenKind.RBRACE,
                ".": TokenKind.DOT,
                ",": TokenKind.COMMA,
                ";": TokenKind.SEMICOLON,
                "=": TokenKind.EQUALS,
            }
            kind = single_map.get(ch, TokenKind.OPERATOR)
            tok = Token(
                kind,
                ch,
                Range(Position(line_idx, col), Position(line_idx, col + 1)),
            )
            tokens.append(tok)
            prev_significant = tok
            col += 1

        tokens.append(
            Token(
                TokenKind.NEWLINE,
                "\n",
                Range(Position(line_idx, n), Position(line_idx, n)),
            )
        )

    return tokens


def _strip_comment_prefix(comment_line: str) -> str:
    stripped = comment_line.strip()
    if stripped.startswith("%{") or stripped.startswith("%}"):
        return ""
    if stripped.startswith("#{") or stripped.startswith("#}"):
        return ""
    while stripped.startswith("%") or stripped.startswith("#"):
        stripped = stripped[1:]
    return stripped.strip()


def _extract_leading_doc_comment(lines: list[str], def_line: int) -> str:
    """Extract contiguous comment block above `def_line` (or inside body right below)."""
    above: list[str] = []
    idx = def_line - 1
    while idx >= 0:
        stripped = lines[idx].strip()
        if not stripped:
            break
        if stripped.startswith("%") or stripped.startswith("#"):
            above.append(_strip_comment_prefix(lines[idx]))
            idx -= 1
        else:
            break
    if above:
        above.reverse()
        text = "\n".join(above).strip()
        if text:
            return text

    # Octave/MATLAB convention: doc comment immediately after the function signature line.
    below: list[str] = []
    idx = def_line + 1
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            if below:
                break
            idx += 1
            continue
        if stripped.startswith("%") or stripped.startswith("#"):
            below.append(_strip_comment_prefix(lines[idx]))
            idx += 1
        else:
            break
    return "\n".join(below).strip()


def _split_logical_lines(tokens: list[Token]) -> list[list[Token]]:
    """Split token stream into logical statements (joining `...` continuations)."""
    logical: list[list[Token]] = []
    current: list[Token] = []
    continued = False

    for tok in tokens:
        if tok.kind == TokenKind.COMMENT:
            if tok.text.startswith("..."):
                continued = True
            continue
        if tok.kind == TokenKind.NEWLINE:
            if continued:
                continued = False
                continue
            if current:
                logical.append(current)
                current = []
            continue
        continued = False
        current.append(tok)

    if current:
        logical.append(current)
    return logical


def _parse_function_header(
    stmt: list[Token], lines: list[str], is_method: bool = False, class_name: str | None = None
) -> FunctionSymbol | None:
    """Parse `function [out] = name(in1, in2 = default)` logical statement."""
    if not stmt or stmt[0].kind != TokenKind.IDENT or stmt[0].text != "function":
        return None
    if len(stmt) < 2:
        return None

    idx = 1
    returns: list[str] = []

    # Check for return values: `function y = foo(...)` or `function [a, b] = foo(...)`
    eq_idx = next((i for i, t in enumerate(stmt) if t.kind == TokenKind.EQUALS), None)
    lparen_idx = next((i for i, t in enumerate(stmt) if t.kind == TokenKind.LPAREN), None)

    if eq_idx is not None and (lparen_idx is None or eq_idx < lparen_idx):
        for t in stmt[1:eq_idx]:
            if t.kind == TokenKind.IDENT:
                returns.append(t.text)
        idx = eq_idx + 1

    if idx >= len(stmt) or stmt[idx].kind != TokenKind.IDENT:
        return None

    name_tok = stmt[idx]
    params: list[str] = []
    param_defaults: dict[str, str] = {}

    if lparen_idx is not None and lparen_idx > idx:
        rparen_idx = next(
            (i for i in range(len(stmt) - 1, lparen_idx, -1) if stmt[i].kind == TokenKind.RPAREN),
            len(stmt),
        )
        arg_tokens = stmt[lparen_idx + 1 : rparen_idx]
        current_arg: list[Token] = []
        depth = 0
        for t in arg_tokens:
            if t.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                depth += 1
            elif t.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                depth = max(0, depth - 1)
            if t.kind == TokenKind.COMMA and depth == 0:
                if current_arg and current_arg[0].kind == TokenKind.IDENT:
                    pname = current_arg[0].text
                    params.append(pname)
                    if len(current_arg) >= 3 and current_arg[1].kind == TokenKind.EQUALS:
                        param_defaults[pname] = " ".join(x.text for x in current_arg[2:])
                current_arg = []
            else:
                current_arg.append(t)
        if current_arg and current_arg[0].kind == TokenKind.IDENT:
            pname = current_arg[0].text
            params.append(pname)
            if len(current_arg) >= 3 and current_arg[1].kind == TokenKind.EQUALS:
                param_defaults[pname] = " ".join(x.text for x in current_arg[2:])

    def_line = stmt[0].range.start.line
    doc_comment = _extract_leading_doc_comment(lines, def_line)
    fn = FunctionSymbol(
        name=name_tok.text,
        range=Range(stmt[0].range.start, stmt[-1].range.end),
        name_range=name_tok.range,
        params=params,
        param_defaults=param_defaults,
        returns=returns,
        doc_comment=doc_comment,
        is_method=is_method,
        class_name=class_name,
    )

    for t in stmt[1:eq_idx] if eq_idx is not None and (lparen_idx is None or eq_idx < lparen_idx) else []:
        if t.kind == TokenKind.IDENT:
            fn.variables[t.text] = VariableSymbol(
                name=t.text, kind="return", range=t.range, scope_name=fn.name
            )
    for p in params:
        # Locate token for param range
        p_tok = next(
            (t for t in stmt[idx + 1 :] if t.kind == TokenKind.IDENT and t.text == p),
            name_tok,
        )
        fn.variables[p] = VariableSymbol(
            name=p, kind="param", range=p_tok.range, scope_name=fn.name
        )

    return fn


def _record_statement_variables(
    stmt: list[Token],
    variables: dict[str, VariableSymbol],
    struct_fields: dict[str, set[str]],
    scope_name: str,
) -> None:
    """Extract assignments, loop vars, declarations, and struct fields from a statement."""
    if not stmt:
        return

    first = stmt[0]
    if first.kind == TokenKind.IDENT and first.text in ("for", "parfor"):
        if len(stmt) >= 3 and stmt[1].kind == TokenKind.IDENT and stmt[2].kind == TokenKind.EQUALS:
            v = stmt[1]
            variables.setdefault(
                v.text, VariableSymbol(name=v.text, kind="loop", range=v.range, scope_name=scope_name)
            )
        return

    if first.kind == TokenKind.IDENT and first.text == "catch":
        if len(stmt) >= 2 and stmt[1].kind == TokenKind.IDENT:
            v = stmt[1]
            variables.setdefault(
                v.text, VariableSymbol(name=v.text, kind="catch", range=v.range, scope_name=scope_name)
            )
        return

    if first.kind == TokenKind.IDENT and first.text in ("global", "persistent"):
        for t in stmt[1:]:
            if t.kind == TokenKind.IDENT:
                variables.setdefault(
                    t.text,
                    VariableSymbol(name=t.text, kind=first.text, range=t.range, scope_name=scope_name),
                )
        return

    # Record dotted field accesses anywhere in the statement (e.g. s.alpha, obj.prop)
    for i in range(len(stmt) - 2):
        if (
            stmt[i].kind == TokenKind.IDENT
            and stmt[i + 1].kind == TokenKind.DOT
            and stmt[i + 2].kind == TokenKind.IDENT
        ):
            struct_fields.setdefault(stmt[i].text, set()).add(stmt[i + 2].text)

    # Split statement on semicolons / commas at depth 0 for multi-assignment lines (`a = 1; b = 2;`)
    sub_stmts: list[list[Token]] = []
    cur: list[Token] = []
    depth = 0
    for t in stmt:
        if t.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
            depth += 1
        elif t.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
            depth = max(0, depth - 1)
        if t.kind == TokenKind.SEMICOLON and depth == 0:
            if cur:
                sub_stmts.append(cur)
                cur = []
        else:
            cur.append(t)
    if cur:
        sub_stmts.append(cur)

    for sub in sub_stmts:
        # Strip leading single-line clause keywords (`else s = 0`, `otherwise s = 0`)
        while sub and sub[0].kind == TokenKind.IDENT and sub[0].text in ("else", "otherwise", "unwind_protect_cleanup"):
            sub = sub[1:]
        if not sub:
            continue

        # Look for top-level '=' assignment (not inside parens/brackets)
        depth = 0
        eq_idx: int | None = None
        for i, t in enumerate(sub):
            if t.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                depth += 1
            elif t.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                depth = max(0, depth - 1)
            elif t.kind == TokenKind.EQUALS and depth == 0:
                eq_idx = i
                break

        if eq_idx is None or eq_idx == 0:
            continue

        lhs = sub[:eq_idx]
        rhs = sub[eq_idx + 1 :]
        inferred_cls: str | None = None
        if rhs and rhs[0].kind == TokenKind.IDENT and (
            len(rhs) == 1 or rhs[1].kind == TokenKind.LPAREN
        ):
            if rhs[0].text == "struct":
                inferred_cls = "struct"
            elif rhs[0].text[0].isupper():
                inferred_cls = rhs[0].text

        # Simple `x = ...`
        if len(lhs) == 1 and lhs[0].kind == TokenKind.IDENT and lhs[0].text not in _KEYWORDS:
            v = lhs[0]
            existing = variables.get(v.text)
            if existing is None:
                variables[v.text] = VariableSymbol(
                    name=v.text,
                    kind="local",
                    range=v.range,
                    scope_name=scope_name,
                    inferred_class=inferred_cls,
                )
            elif inferred_cls and existing.inferred_class is None:
                existing.inferred_class = inferred_cls
        # Multi-output `[a, b] = ...`
        elif lhs[0].kind == TokenKind.LBRACKET:
            for t in lhs:
                if t.kind == TokenKind.IDENT and t.text != "~" and t.text not in _KEYWORDS:
                    variables.setdefault(
                        t.text,
                        VariableSymbol(
                            name=t.text, kind="local", range=t.range, scope_name=scope_name
                        ),
                    )
        # Indexed / field assignment `s.field = ...` or `arr(i) = ...`
        elif lhs[0].kind == TokenKind.IDENT and lhs[0].text not in _KEYWORDS:
            v = lhs[0]
            variables.setdefault(
                v.text,
                VariableSymbol(name=v.text, kind="local", range=v.range, scope_name=scope_name),
            )


def parse_document(text: str) -> ParseResult:
    """Parse an Octave/MATLAB document into functions, classes, variables, and struct fields."""
    lines = text.splitlines()
    tokens = tokenize_octave(text)
    stmts = _split_logical_lines(tokens)
    comments = [t for t in tokens if t.kind == TokenKind.COMMENT]

    result = ParseResult(comments=comments, tokens=tokens, lines=lines)
    block_stack: list[tuple[str, object | None]] = []
    current_class: ClassSymbol | None = None
    in_properties_block = False
    in_methods_block = False

    for stmt in stmts:
        if not stmt:
            continue
        head = stmt[0].text if stmt[0].kind == TokenKind.IDENT else ""

        if head == "classdef" and len(stmt) >= 2 and stmt[1].kind == TokenKind.IDENT:
            cls_name_tok = stmt[1]
            superclasses = [
                t.text
                for i, t in enumerate(stmt[2:], start=2)
                if t.kind == TokenKind.IDENT and i > 2
            ]
            cls = ClassSymbol(
                name=cls_name_tok.text,
                range=Range(stmt[0].range.start, stmt[-1].range.end),
                name_range=cls_name_tok.range,
                superclasses=superclasses,
                doc_comment=_extract_leading_doc_comment(lines, stmt[0].range.start.line),
            )
            result.classes.append(cls)
            current_class = cls
            block_stack.append(("classdef", cls))
            continue

        if head == "properties" and current_class is not None:
            in_properties_block = True
            block_stack.append(("properties", None))
            continue

        if head == "methods" and current_class is not None:
            in_methods_block = True
            block_stack.append(("methods", None))
            continue

        if head == "function":
            fn = _parse_function_header(
                stmt,
                lines,
                is_method=in_methods_block and current_class is not None,
                class_name=current_class.name if (in_methods_block and current_class) else None,
            )
            if fn is not None:
                # Find enclosing function if any (nested function)
                parent_fn = next(
                    (obj for kind, obj in reversed(block_stack) if kind == "function" and isinstance(obj, FunctionSymbol)),
                    None,
                )
                if in_methods_block and current_class is not None:
                    current_class.methods.append(fn)
                elif parent_fn is not None:
                    parent_fn.nested_functions.append(fn)
                else:
                    result.functions.append(fn)
                block_stack.append(("function", fn))
                continue

        if head in _BLOCK_OPENERS:
            block_stack.append((head, None))
            # Record loop/catch variable inside the enclosing scope
            active_fn = next(
                (obj for kind, obj in reversed(block_stack) if kind == "function" and isinstance(obj, FunctionSymbol)),
                None,
            )
            if active_fn is not None:
                _record_statement_variables(
                    stmt, active_fn.variables, active_fn.struct_fields, active_fn.name
                )
            else:
                _record_statement_variables(
                    stmt, result.script_variables, result.struct_fields, "<script>"
                )
            continue

        if head in _BLOCK_CLOSERS:
            if block_stack:
                closed_kind, closed_obj = block_stack.pop()
                end_pos = stmt[-1].range.end
                if closed_kind == "function" and isinstance(closed_obj, FunctionSymbol):
                    closed_obj.range = Range(closed_obj.range.start, end_pos)
                elif closed_kind == "classdef" and isinstance(closed_obj, ClassSymbol):
                    closed_obj.range = Range(closed_obj.range.start, end_pos)
                    current_class = None
                elif closed_kind == "properties":
                    in_properties_block = False
                elif closed_kind == "methods":
                    in_methods_block = False
            continue

        # Class property declaration inside `properties ... end`
        if in_properties_block and current_class is not None and stmt[0].kind == TokenKind.IDENT:
            prop_tok = stmt[0]
            eq_i = next((i for i, t in enumerate(stmt) if t.kind == TokenKind.EQUALS), None)
            default_val = " ".join(t.text for t in stmt[eq_i + 1 :]) if eq_i is not None else None
            current_class.properties.append(
                PropertySymbol(
                    name=prop_tok.text,
                    range=prop_tok.range,
                    default_value=default_val,
                    doc_comment=_extract_leading_doc_comment(lines, prop_tok.range.start.line),
                )
            )
            continue

        active_fn = next(
            (obj for kind, obj in reversed(block_stack) if kind == "function" and isinstance(obj, FunctionSymbol)),
            None,
        )
        if active_fn is not None:
            _record_statement_variables(
                stmt, active_fn.variables, active_fn.struct_fields, active_fn.name
            )
        else:
            _record_statement_variables(
                stmt, result.script_variables, result.struct_fields, "<script>"
            )

    # Close any unclosed functions/classes at EOF so scope ranges remain useful while editing
    eof_pos = Position(max(0, len(lines) - 1), len(lines[-1]) if lines else 0)
    for kind, obj in reversed(block_stack):
        if kind == "function" and isinstance(obj, FunctionSymbol):
            obj.range = Range(obj.range.start, eof_pos)
        elif kind == "classdef" and isinstance(obj, ClassSymbol):
            obj.range = Range(obj.range.start, eof_pos)

    return result


def word_at_position(lines: list[str], line: int, character: int) -> tuple[str, Range] | None:
    """Return the identifier (or dotted chain token) at `(line, character)`."""
    if line < 0 or line >= len(lines):
        return None
    text = lines[line]
    col = min(max(character, 0), len(text))

    # If cursor sits right after an identifier char, step back one to capture word
    if col == len(text) or (col > 0 and not (text[col].isalnum() or text[col] == "_")):
        if col > 0 and (text[col - 1].isalnum() or text[col - 1] == "_"):
            col -= 1
        else:
            return None

    if not (text[col].isalnum() or text[col] == "_"):
        return None

    start = col
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
        start -= 1
    end = col + 1
    while end < len(text) and (text[end].isalnum() or text[end] == "_"):
        end += 1

    word = text[start:end]
    if not word or word[0].isdigit():
        return None
    return word, Range(Position(line, start), Position(line, end))


def analyze_cursor_context(text: str, line: int, character: int) -> CursorContext:
    """Inspect syntax context at `(line, character)` for completion & signature help."""
    lines = text.splitlines()
    if line < 0 or line >= len(lines):
        return CursorContext(kind="identifier")

    line_text = lines[line]
    col = min(max(character, 0), len(line_text))

    # Check tokens up to cursor position to determine comment/string/paren state
    prefix_text = "\n".join(lines[:line] + [line_text[:col]])
    tokens = tokenize_octave(prefix_text)

    # Strip trailing synthetic NEWLINE
    if tokens and tokens[-1].kind == TokenKind.NEWLINE:
        tokens.pop()

    # Inside comment?
    if tokens and tokens[-1].kind == TokenKind.COMMENT and tokens[-1].range.end.line == line:
        if tokens[-1].range.end.character >= col:
            return CursorContext(kind="comment", in_comment=True)

    # Check if cursor is inside an unclosed string literal on current line
    if tokens and tokens[-1].kind == TokenKind.STRING and tokens[-1].range.end.line == line:
        tok = tokens[-1]
        raw = tok.text
        unclosed = (raw.startswith('"') and (len(raw) == 1 or not raw.endswith('"'))) or (
            raw.startswith("'") and (len(raw) == 1 or not raw.endswith("'"))
        )
        if unclosed or tok.range.end.character > col:
            str_prefix = raw[1 : col - tok.range.start.character + 1] if unclosed else raw[1:-1]
            call = _find_enclosing_call(tokens[:-1])
            if call and call.func_name in FILE_PATH_FUNCTIONS:
                return CursorContext(
                    kind="file_path",
                    prefix=str_prefix,
                    call=call,
                    in_string=True,
                )
            return CursorContext(
                kind="string",
                prefix=str_prefix,
                call=call,
                in_string=True,
            )

    call = _find_enclosing_call(tokens)

    # Check command-style syntax at start of line (`cd foo`, `addpath ./dir`, `load data`)
    line_before = line_text[:col]
    cmd_match = re.match(r"^\s*([A-Za-z_]\w*)\s+([^\s()=;]+)?$", line_before)
    if cmd_match:
        cmd_name = cmd_match.group(1)
        arg_prefix = cmd_match.group(2) or ""
        if cmd_name not in _KEYWORDS and not arg_prefix.startswith("="):
            if cmd_name in FILE_PATH_FUNCTIONS:
                return CursorContext(
                    kind="file_path",
                    prefix=arg_prefix,
                    command_name=cmd_name,
                    call=call,
                )

    # Check member access (`obj.` or `obj.prop`)
    member_match = re.search(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\.([A-Za-z_]\w*)?$", line_before)
    if member_match:
        return CursorContext(
            kind="member",
            base_expr=member_match.group(1),
            prefix=member_match.group(2) or "",
            call=call,
        )

    ident_match = re.search(r"([A-Za-z_]\w*)$", line_before)
    ident_prefix = ident_match.group(1) if ident_match else ""
    return CursorContext(kind="identifier", prefix=ident_prefix, call=call)


def _find_enclosing_call(tokens: list[Token]) -> CallContext | None:
    """Walk tokens backwards from cursor to find the innermost unclosed function call."""
    paren_stack: list[tuple[int, int]] = []  # (token_idx, comma_count)
    bracket_depth = 0
    brace_depth = 0

    for idx, tok in enumerate(tokens):
        if tok.kind == TokenKind.LPAREN:
            paren_stack.append((idx, 0))
        elif tok.kind == TokenKind.RPAREN:
            if paren_stack:
                paren_stack.pop()
        elif tok.kind == TokenKind.LBRACKET:
            bracket_depth += 1
        elif tok.kind == TokenKind.RBRACKET:
            bracket_depth = max(0, bracket_depth - 1)
        elif tok.kind == TokenKind.LBRACE:
            brace_depth += 1
        elif tok.kind == TokenKind.RBRACE:
            brace_depth = max(0, brace_depth - 1)
        elif tok.kind == TokenKind.COMMA and paren_stack:
            # Count commas only at the top of the innermost unclosed paren
            top_idx, count = paren_stack[-1]
            # Check inner bracket/brace balance inside that paren by checking simply:
            # Actually track depth per paren cleanly:
            paren_stack[-1] = (top_idx, count + 1)

    if not paren_stack:
        return None

    # Re-walk from innermost open paren to count only top-level commas inside it
    open_idx, _ = paren_stack[-1]
    if open_idx <= 0 or tokens[open_idx - 1].kind != TokenKind.IDENT:
        return None

    func_tok = tokens[open_idx - 1]
    if func_tok.text in _KEYWORDS:
        return None

    p_depth = 0
    b_depth = 0
    c_depth = 0
    commas = 0
    for tok in tokens[open_idx + 1 :]:
        if tok.kind == TokenKind.LPAREN:
            p_depth += 1
        elif tok.kind == TokenKind.RPAREN:
            p_depth = max(0, p_depth - 1)
        elif tok.kind == TokenKind.LBRACKET:
            b_depth += 1
        elif tok.kind == TokenKind.RBRACKET:
            b_depth = max(0, b_depth - 1)
        elif tok.kind == TokenKind.LBRACE:
            c_depth += 1
        elif tok.kind == TokenKind.RBRACE:
            c_depth = max(0, c_depth - 1)
        elif tok.kind == TokenKind.COMMA and p_depth == 0 and b_depth == 0 and c_depth == 0:
            commas += 1

    return CallContext(
        func_name=func_tok.text,
        active_param=commas,
        open_paren=tokens[open_idx].range.start,
    )
