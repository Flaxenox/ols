"""Real-time diagnostics engine combining Octave __parse_file__ and safe static analysis."""

from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path

from lsprotocol import types

from octave_lsp.config import ServerConfig
from octave_lsp.introspection import OctaveIntrospector
from octave_lsp.octave import OctaveClient, OctaveError, encode_octave_utf8_expr
from octave_lsp.parser import (
    FunctionSymbol,
    ParseResult,
    Range,
    Token,
    TokenKind,
    _split_logical_lines,
)
from octave_lsp.workspace import WorkspaceIndex

logger = logging.getLogger(__name__)

_PARSE_ERROR_RE = re.compile(
    r"(?:syntax|parse)\s+error\s+near\s+line\s+(\d+),\s+column\s+(\d+)",
    re.IGNORECASE,
)
_GENERIC_LINE_RE = re.compile(r"near\s+line\s+(\d+)(?:,\s*column\s+(\d+))?", re.IGNORECASE)
_FN_MISMATCH_RE = re.compile(
    r"warning:\s*function name '([^']+)' does not agree with function filename",
    re.IGNORECASE,
)

_DYNAMIC_SCOPE_CALLS = frozenset(
    {"load", "eval", "evalin", "assignin", "source", "addpath", "pkg", "import", "save", "whos"}
)

_IMPLICIT_IDENTIFIERS = frozenset(
    {
        "ans",
        "eps",
        "false",
        "i",
        "inf",
        "Inf",
        "j",
        "nan",
        "NaN",
        "nargin",
        "nargout",
        "pi",
        "true",
        "varargin",
        "varargout",
        "__FILE__",
        "__LINE__",
        "end",
    }
)

_STATEMENT_NO_SEMI_HEADS = frozenset(
    {
        "function",
        "classdef",
        "properties",
        "methods",
        "events",
        "enumeration",
        "if",
        "elseif",
        "else",
        "endif",
        "for",
        "parfor",
        "endfor",
        "endparfor",
        "while",
        "endwhile",
        "switch",
        "case",
        "otherwise",
        "endswitch",
        "try",
        "catch",
        "end_try_catch",
        "unwind_protect",
        "unwind_protect_cleanup",
        "end_unwind_protect",
        "end",
        "endfunction",
        "endclassdef",
        "endproperties",
        "endmethods",
        "endevents",
        "endenumeration",
        "global",
        "persistent",
        "return",
        "break",
        "continue",
        "do",
        "until",
    }
)

_QUIET_OUTPUT_FUNCTIONS = frozenset(
    {"disp", "display", "printf", "fprintf", "sprintf", "error", "warning", "assert", "clc", "clear"}
)

_BLOCK_CLOSER_TO_OPENER: dict[str, set[str]] = {
    "endif": {"if"},
    "endfor": {"for"},
    "endparfor": {"parfor"},
    "endwhile": {"while"},
    "endswitch": {"switch"},
    "end_try_catch": {"try"},
    "end_unwind_protect": {"unwind_protect"},
    "endfunction": {"function"},
    "endclassdef": {"classdef"},
    "endproperties": {"properties"},
    "endmethods": {"methods"},
    "endevents": {"events"},
    "endenumeration": {"enumeration"},
    "until": {"do"},
}

_BLOCK_OPENER_SET = frozenset(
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
        "do",
    }
)


def _to_lsp_range(rng: Range) -> types.Range:
    return types.Range(
        start=types.Position(line=rng.start.line, character=rng.start.character),
        end=types.Position(line=rng.end.line, character=rng.end.character),
    )


def _make_line_range(lines: list[str], line_0: int, col_0: int) -> types.Range:
    if not lines:
        return types.Range(
            start=types.Position(line=0, character=0),
            end=types.Position(line=0, character=1),
        )
    clamped_line = min(max(line_0, 0), len(lines) - 1)
    line_text = lines[clamped_line]
    start_col = min(max(col_0, 0), len(line_text))
    end_col = start_col + 1 if start_col < len(line_text) else start_col
    # Extend over identifier or operator token if present at start_col
    if start_col < len(line_text) and (line_text[start_col].isalnum() or line_text[start_col] == "_"):
        end_col = start_col + 1
        while end_col < len(line_text) and (line_text[end_col].isalnum() or line_text[end_col] == "_"):
            end_col += 1
    return types.Range(
        start=types.Position(line=clamped_line, character=start_col),
        end=types.Position(line=clamped_line, character=end_col),
    )


async def _run_octave_parse_file(
    text: str,
    doc_path: Path | None,
    octave: OctaveClient,
    lines: list[str],
) -> tuple[list[types.Diagnostic], str | None]:
    """Run Octave's non-executing `__parse_file__` on a temp snapshot of `text`.

    Returns `(diagnostics, parse_error_message)`.
    """
    if not octave.is_running:
        return ([], None)

    stem = doc_path.stem if doc_path and doc_path.stem else "octave_lsp_buffer"
    # Ensure safe filename stem for temp snapshot
    safe_stem = re.sub(r"[^A-Za-z0-9_]", "_", stem) or "octave_lsp_buffer"

    with tempfile.TemporaryDirectory(prefix="octave_lsp_") as tmpdir:
        tmp_file = Path(tmpdir) / f"{safe_stem}.m"
        tmp_file.write_text(text, encoding="utf-8")
        encoded = encode_octave_utf8_expr(str(tmp_file))
        code = (
            "try\n"
            f"  __parse_file__({encoded});\n"
            "  printf('__PARSE_OK__\\n');\n"
            "catch err\n"
            "  printf('__PARSE_ERR_ID__:%s\\n', err.identifier);\n"
            "  printf('__PARSE_ERR_MSG__:%s\\n', err.message);\n"
            "end_try_catch\n"
        )
        try:
            raw = await octave.evaluate(code, timeout=4.0)
        except OctaveError as exc:
            logger.debug("__parse_file__ evaluation error: %s", exc)
            return ([], None)

    diags: list[types.Diagnostic] = []
    err_msg: str | None = None
    err_id: str | None = None

    for raw_line in raw.splitlines():
        if raw_line.startswith("__PARSE_ERR_ID__:"):
            err_id = raw_line[len("__PARSE_ERR_ID__:") :].strip()
        elif raw_line.startswith("__PARSE_ERR_MSG__:"):
            err_msg = raw_line[len("__PARSE_ERR_MSG__:") :].strip()

    if err_msg:
        m = _PARSE_ERROR_RE.search(err_msg) or _GENERIC_LINE_RE.search(err_msg)
        if m:
            line_0 = max(0, int(m.group(1)) - 1)
            col_1 = int(m.group(2)) if m.group(2) is not None else 1
            col_0 = max(0, col_1 - 1)
            rng = _make_line_range(lines, line_0, col_0)
        else:
            rng = _make_line_range(lines, 0, 0)

        # Strip temporary file path from message so diagnostic text is clean
        clean_msg = re.sub(r"\s+in\s+file\s+\S+$", "", err_msg).strip()
        diags.append(
            types.Diagnostic(
                range=rng,
                severity=types.DiagnosticSeverity.Error,
                code=err_id or "Octave:parse-error",
                source="octave",
                message=clean_msg,
            )
        )

    return (diags, err_msg)


def _split_statements(tokens: list[Token]) -> list[list[Token]]:
    """Split tokens into individual statements (handling `;` and single-line `if ... end`)."""
    logical_lines = _split_logical_lines(tokens)
    stmts: list[list[Token]] = []
    for line_tokens in logical_lines:
        cur: list[Token] = []
        depth = 0
        for tok in line_tokens:
            if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                depth += 1
            elif tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                depth = max(0, depth - 1)
            if tok.kind == TokenKind.SEMICOLON and depth == 0:
                cur.append(tok)
                if cur:
                    stmts.append(cur)
                    cur = []
            elif tok.kind == TokenKind.COMMA and depth == 0:
                # Split on top-level comma when starting/ending block keywords (`if c, x = 1, end`)
                head_txt = cur[0].text if cur and cur[0].kind == TokenKind.IDENT else ""
                if head_txt in _BLOCK_OPENER_SET or head_txt in ("else", "elseif", "otherwise"):
                    if cur:
                        stmts.append(cur)
                        cur = []
                else:
                    cur.append(tok)
            else:
                cur.append(tok)
        if cur:
            stmts.append(cur)

    # Also split trailing block closers after comma (`x = 1, end`) and leading `else`/`otherwise` (`else s = 0`)
    final_stmts: list[list[Token]] = []
    for stmt in stmts:
        working = stmt
        if (
            len(working) >= 2
            and working[0].kind == TokenKind.IDENT
            and working[0].text in ("else", "otherwise", "unwind_protect_cleanup")
        ):
            final_stmts.append([working[0]])
            working = working[1:]
        if (
            len(working) >= 3
            and working[-1].kind == TokenKind.IDENT
            and (working[-1].text == "end" or working[-1].text in _BLOCK_CLOSER_TO_OPENER)
            and working[-2].kind == TokenKind.COMMA
        ):
            final_stmts.append(working[:-2])
            final_stmts.append([working[-1]])
        elif working:
            final_stmts.append(working)
    return final_stmts


def _extract_lambda_params(stmt: list[Token]) -> set[str]:
    """Collect parameter names introduced by `@(p1, p2)` anonymous functions in `stmt`."""
    params: set[str] = set()
    i = 0
    while i < len(stmt) - 1:
        if stmt[i].text == "@" and stmt[i + 1].kind == TokenKind.LPAREN:
            j = i + 2
            depth = 1
            while j < len(stmt) and depth > 0:
                if stmt[j].kind == TokenKind.LPAREN:
                    depth += 1
                elif stmt[j].kind == TokenKind.RPAREN:
                    depth -= 1
                    if depth == 0:
                        break
                elif stmt[j].kind == TokenKind.IDENT and depth == 1:
                    params.add(stmt[j].text)
                j += 1
            i = j + 1
        else:
            i += 1
    return params


def _check_static_syntax(
    parsed: ParseResult, has_octave_parse_error: bool
) -> list[types.Diagnostic]:
    """Detect balanced-delimiter, block-nesting, and malformed-header syntax issues."""
    diags: list[types.Diagnostic] = []
    tokens = parsed.tokens

    # 1. Balanced delimiters (), [], {}
    delim_stack: list[Token] = []
    matching = {
        TokenKind.RPAREN: TokenKind.LPAREN,
        TokenKind.RBRACKET: TokenKind.LBRACKET,
        TokenKind.RBRACE: TokenKind.LBRACE,
    }
    opener_names = {
        TokenKind.LPAREN: "(",
        TokenKind.LBRACKET: "[",
        TokenKind.LBRACE: "{",
    }

    for tok in tokens:
        if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
            delim_stack.append(tok)
        elif tok.kind in matching:
            expected = matching[tok.kind]
            if not delim_stack or delim_stack[-1].kind != expected:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(tok.range),
                        severity=types.DiagnosticSeverity.Error,
                        code="unmatched-delimiter",
                        source="octave-lsp",
                        message=f"Unmatched closing '{tok.text}'.",
                    )
                )
            else:
                delim_stack.pop()

    for unclosed in delim_stack:
        diags.append(
            types.Diagnostic(
                range=_to_lsp_range(unclosed.range),
                severity=types.DiagnosticSeverity.Error,
                code="unclosed-delimiter",
                source="octave-lsp",
                message=f"Unclosed '{opener_names[unclosed.kind]}'.",
            )
        )

    # 2. Balanced block keywords (respecting `end` used as array index inside () or {})
    stmts = _split_statements(tokens)
    block_stack: list[Token] = []
    is_single_file_function = (
        len(stmts) > 0
        and stmts[0][0].kind == TokenKind.IDENT
        and stmts[0][0].text == "function"
        and sum(1 for s in stmts if s[0].kind == TokenKind.IDENT and s[0].text == "function") == 1
        and not parsed.classes
    )

    for stmt in stmts:
        head = stmt[0]
        if head.kind != TokenKind.IDENT:
            continue

        # Malformed function header check
        if head.text == "function":
            if len(stmt) < 2:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(head.range),
                        severity=types.DiagnosticSeverity.Error,
                        code="malformed-function",
                        source="octave-lsp",
                        message="Malformed function declaration: missing function name.",
                    )
                )
            else:
                eq_idx = next((i for i, t in enumerate(stmt) if t.kind == TokenKind.EQUALS), None)
                lparen_idx = next((i for i, t in enumerate(stmt) if t.kind == TokenKind.LPAREN), None)
                name_idx = eq_idx + 1 if (eq_idx is not None and (lparen_idx is None or eq_idx < lparen_idx)) else 1
                if name_idx >= len(stmt) or stmt[name_idx].kind != TokenKind.IDENT:
                    diags.append(
                        types.Diagnostic(
                            range=_to_lsp_range(stmt[min(name_idx, len(stmt) - 1)].range),
                            severity=types.DiagnosticSeverity.Error,
                            code="malformed-function",
                            source="octave-lsp",
                            message="Malformed function declaration: invalid or missing function name.",
                        )
                    )

        if head.text in _BLOCK_OPENER_SET:
            block_stack.append(head)
            continue

        if head.text == "end":
            if not block_stack:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(head.range),
                        severity=types.DiagnosticSeverity.Error,
                        code="unmatched-end",
                        source="octave-lsp",
                        message="Unexpected 'end' with no matching block opener.",
                    )
                )
            else:
                block_stack.pop()
            continue

        if head.text in _BLOCK_CLOSER_TO_OPENER:
            expected_openers = _BLOCK_CLOSER_TO_OPENER[head.text]
            if not block_stack:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(head.range),
                        severity=types.DiagnosticSeverity.Error,
                        code="unmatched-end",
                        source="octave-lsp",
                        message=f"Unexpected '{head.text}' with no matching block opener.",
                    )
                )
            elif block_stack[-1].text not in expected_openers:
                top = block_stack.pop()
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(head.range),
                        severity=types.DiagnosticSeverity.Error,
                        code="mismatched-end",
                        source="octave-lsp",
                        message=f"'{head.text}' closes '{top.text}' opened on line {top.range.start.line + 1}.",
                    )
                )
            else:
                block_stack.pop()

    for unclosed in block_stack:
        # In GNU Octave, a standalone single-function .m file without `endfunction` is valid.
        if unclosed.text == "function" and is_single_file_function and len(block_stack) == 1:
            continue
        diags.append(
            types.Diagnostic(
                range=_to_lsp_range(unclosed.range),
                severity=types.DiagnosticSeverity.Error,
                code="unclosed-block",
                source="octave-lsp",
                message=f"Unclosed '{unclosed.text}' block.",
            )
        )

    # 3. Trailing binary operator syntax check if Octave __parse_file__ didn't already report one
    if not has_octave_parse_error:
        _binary_trail = {"+", "-", "*", "/", "\\", "^", "==", "~=", "!=", "<", "<=", ">", ">=", "&&", "||", "="}
        for stmt in stmts:
            cleaned = [t for t in stmt if t.kind != TokenKind.SEMICOLON]
            if cleaned and cleaned[-1].kind in (TokenKind.OPERATOR, TokenKind.EQUALS) and cleaned[-1].text in _binary_trail:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(cleaned[-1].range),
                        severity=types.DiagnosticSeverity.Error,
                        code="invalid-expression",
                        source="octave-lsp",
                        message=f"Incomplete expression near trailing '{cleaned[-1].text}'.",
                    )
                )

    return diags


def _find_top_level_equals_in_condition(stmt: list[Token]) -> Token | None:
    """Detect suspicious single `=` inside `if`/`elseif`/`while` conditions."""
    if not stmt or stmt[0].kind != TokenKind.IDENT:
        return None
    if stmt[0].text not in ("if", "elseif", "while", "until"):
        return None
    depth = 0
    for tok in stmt[1:]:
        if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
            depth += 1
        elif tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
            depth = max(0, depth - 1)
        elif tok.kind == TokenKind.EQUALS and depth <= 1:
            return tok
    return None


def _statement_uses_dynamic_scope(stmts: list[list[Token]], fn: FunctionSymbol) -> bool:
    start_line = fn.range.start.line
    end_line = fn.range.end.line
    for stmt in stmts:
        line = stmt[0].range.start.line
        if line < start_line or line > end_line:
            continue
        for tok in stmt:
            if tok.kind == TokenKind.IDENT and tok.text in _DYNAMIC_SCOPE_CALLS:
                return True
    return False


async def _analyze_function_semantics(
    fn: FunctionSymbol,
    stmts: list[list[Token]],
    uri: str,
    parsed: ParseResult,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
    config: ServerConfig,
    parent_vars: set[str] | None = None,
) -> list[types.Diagnostic]:
    """Run static undefined-symbol and unused-variable checks inside a function scope."""
    diags: list[types.Diagnostic] = []
    dynamic = _statement_uses_dynamic_scope(stmts, fn)

    fn_start = fn.range.start.line
    fn_end = fn.range.end.line

    # Collect statements directly inside this function (excluding nested function bodies)
    nested_ranges = [(nf.range.start.line, nf.range.end.line) for nf in fn.nested_functions]

    def _in_nested(line: int) -> bool:
        return any(ns <= line <= ne for ns, ne in nested_ranges)

    fn_stmts = [
        s
        for s in stmts
        if fn_start < s[0].range.start.line <= fn_end and not _in_nested(s[0].range.start.line)
    ]

    visible_vars = set(fn.variables.keys())
    if parent_vars:
        visible_vars |= parent_vars
    if fn.is_method:
        visible_vars.add("obj")

    known_local_funcs = {f.name for f in parsed.all_functions()} | {c.name for c in parsed.classes}
    catalog = introspector.catalog

    # Track variable reads and undefined references
    read_names: set[str] = set()
    # Also include nested function reads so outer variables used by nested closures aren't marked unused
    for nf in fn.nested_functions:
        for s in stmts:
            if nf.range.start.line < s[0].range.start.line <= nf.range.end.line:
                for t in s:
                    if t.kind == TokenKind.IDENT:
                        read_names.add(t.text)

    for stmt in fn_stmts:
        head = stmt[0]
        # Skip declarations `global a b` / `persistent a b` for read tracking
        if head.kind == TokenKind.IDENT and head.text in ("global", "persistent"):
            continue
        if head.kind == TokenKind.IDENT and head.text == "function":
            continue

        # Detect LHS of simple assignment so `x = 1` isn't counted as reading `x`
        lhs_end_idx = -1
        depth = 0
        for i, tok in enumerate(stmt):
            if tok.kind in (TokenKind.LPAREN, TokenKind.LBRACKET, TokenKind.LBRACE):
                depth += 1
            elif tok.kind in (TokenKind.RPAREN, TokenKind.RBRACKET, TokenKind.RBRACE):
                depth = max(0, depth - 1)
            elif tok.kind == TokenKind.EQUALS and depth == 0:
                lhs_end_idx = i
                break

        # Command syntax (`hold on`, `grid off`, `clear all`, `pkg load ...`)
        is_command_stmt = (
            len(stmt) >= 2
            and head.kind == TokenKind.IDENT
            and lhs_end_idx == -1
            and head.text not in _STATEMENT_NO_SEMI_HEADS
            and stmt[1].kind == TokenKind.IDENT
        )
        if is_command_stmt:
            cmd_name = head.text
            if (
                config.lint_undefined_symbols
                and not dynamic
                and catalog.warmed
                and cmd_name not in visible_vars
                and cmd_name not in known_local_funcs
                and cmd_name not in catalog.builtins
                and cmd_name not in catalog.load_path_functions
                and cmd_name not in catalog.keywords
                and not workspace.find_function(cmd_name, current_uri=uri)
            ):
                which_info = await introspector.which(cmd_name)
                if which_info is None or not which_info.file:
                    diags.append(
                        types.Diagnostic(
                            range=_to_lsp_range(head.range),
                            severity=types.DiagnosticSeverity.Warning,
                            code="undefined-function",
                            source="octave-lsp",
                            message=f"Undefined function or command '{cmd_name}'.",
                        )
                    )
            continue

        lambda_params = _extract_lambda_params(stmt)
        for i, tok in enumerate(stmt):
            if tok.kind != TokenKind.IDENT:
                continue

            # Ignore member names (`obj.prop`) and function handles (`@foo`)
            prev_tok = stmt[i - 1] if i > 0 else None
            next_tok = stmt[i + 1] if i + 1 < len(stmt) else None
            if prev_tok is not None and prev_tok.kind == TokenKind.DOT:
                continue
            if prev_tok is not None and prev_tok.text == "@":
                if config.lint_undefined_symbols and not dynamic and catalog.warmed:
                    pass
                continue

            # Assignment target `x = ...` or `[a, b] = ...` (only pure target, not `arr(idx) = 1`)
            if i < lhs_end_idx:
                # If `arr(idx) = 1`, `idx` IS read, while `arr` is written
                if prev_tok is not None and prev_tok.kind in (TokenKind.LPAREN, TokenKind.LBRACE, TokenKind.COMMA):
                    if i > 0 and stmt[0].text != "[":
                        read_names.add(tok.text)
                continue

            name = tok.text
            read_names.add(name)

            if name in lambda_params:
                continue

            if not config.lint_undefined_symbols or dynamic or not catalog.warmed:
                continue
            if name in _IMPLICIT_IDENTIFIERS or name in catalog.keywords:
                continue
            if name in visible_vars:
                continue
            if name in known_local_funcs or workspace.find_function(name, current_uri=uri):
                continue
            if workspace.find_class(name):
                continue
            if name in catalog.builtins or name in catalog.load_path_functions:
                continue

            which_info = await introspector.which(name)
            if which_info is not None and (which_info.file or which_info.symbol_type):
                continue

            is_call = next_tok is not None and next_tok.kind == TokenKind.LPAREN
            if is_call:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(tok.range),
                        severity=types.DiagnosticSeverity.Warning,
                        code="undefined-function",
                        source="octave-lsp",
                        message=f"Undefined function '{name}'.",
                    )
                )
            else:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(tok.range),
                        severity=types.DiagnosticSeverity.Warning,
                        code="undefined-variable",
                        source="octave-lsp",
                        message=f"Undefined variable '{name}' in function '{fn.name}'.",
                    )
                )

    if config.lint_unused_variables and not dynamic:
        for var_name, var in fn.variables.items():
            if var_name in ("~", "_", "varargin", "varargout"):
                continue
            if var.kind in ("return", "global", "persistent", "catch"):
                continue
            if fn.is_method and var_name == "obj":
                continue
            if var_name not in read_names:
                if var.kind == "param":
                    diags.append(
                        types.Diagnostic(
                            range=_to_lsp_range(var.range),
                            severity=types.DiagnosticSeverity.Hint,
                            code="unused-parameter",
                            source="octave-lsp",
                            message=f"Unused parameter '{var_name}'.",
                            tags=[types.DiagnosticTag.Unnecessary],
                        )
                    )
                elif var.kind in ("local", "loop"):
                    diags.append(
                        types.Diagnostic(
                            range=_to_lsp_range(var.range),
                            severity=types.DiagnosticSeverity.Warning,
                            code="unused-variable",
                            source="octave-lsp",
                            message=f"Unused variable '{var_name}'.",
                            tags=[types.DiagnosticTag.Unnecessary],
                        )
                    )

    # Recurse into nested functions
    child_visible = set(visible_vars)
    for nf in fn.nested_functions:
        diags.extend(
            await _analyze_function_semantics(
                nf,
                stmts,
                uri,
                parsed,
                workspace,
                introspector,
                config,
                parent_vars=child_visible,
            )
        )

    return diags


def _check_lint_patterns(
    uri: str,
    parsed: ParseResult,
    workspace: WorkspaceIndex,
    config: ServerConfig,
) -> list[types.Diagnostic]:
    """Check assignment-in-condition, unreachable code, filename mismatch, and semicolons."""
    diags: list[types.Diagnostic] = []
    stmts = _split_statements(parsed.tokens)
    entry = workspace.get(uri)

    # 1. Function name vs filename mismatch (single top-level function)
    if entry is not None and entry.path is not None and parsed.functions and not parsed.classes:
        main_fn = parsed.functions[0]
        if main_fn.name != entry.path.stem:
            diags.append(
                types.Diagnostic(
                    range=_to_lsp_range(main_fn.name_range),
                    severity=types.DiagnosticSeverity.Warning,
                    code="function-name-mismatch",
                    source="octave-lsp",
                    message=(
                        f"Primary function '{main_fn.name}' does not match filename "
                        f"'{entry.path.name}'."
                    ),
                )
            )

    # 2. Assignment inside condition & unreachable code
    block_depth = 0
    terminated_at_depth: dict[int, bool] = {}

    for stmt in stmts:
        head = stmt[0]
        head_text = head.text if head.kind == TokenKind.IDENT else ""

        if head_text in ("else", "elseif", "case", "otherwise", "catch", "unwind_protect_cleanup"):
            terminated_at_depth[block_depth] = False
        elif head_text == "end" or head_text in _BLOCK_CLOSER_TO_OPENER:
            terminated_at_depth.pop(block_depth, None)
            block_depth = max(0, block_depth - 1)
            continue

        if terminated_at_depth.get(block_depth, False):
            diags.append(
                types.Diagnostic(
                    range=_to_lsp_range(stmt[0].range),
                    severity=types.DiagnosticSeverity.Warning,
                    code="unreachable-code",
                    source="octave-lsp",
                    message="Unreachable statement.",
                    tags=[types.DiagnosticTag.Unnecessary],
                )
            )

        if head_text in _BLOCK_OPENER_SET:
            eq_tok = _find_top_level_equals_in_condition(stmt)
            if eq_tok is not None:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(eq_tok.range),
                        severity=types.DiagnosticSeverity.Warning,
                        code="assignment-in-condition",
                        source="octave-lsp",
                        message="Assignment '=' used inside condition; did you mean '=='?",
                    )
                )
            block_depth += 1
            terminated_at_depth[block_depth] = False
            continue

        if head_text in ("elseif",):
            eq_tok = _find_top_level_equals_in_condition(stmt)
            if eq_tok is not None:
                diags.append(
                    types.Diagnostic(
                        range=_to_lsp_range(eq_tok.range),
                        severity=types.DiagnosticSeverity.Warning,
                        code="assignment-in-condition",
                        source="octave-lsp",
                        message="Assignment '=' used inside condition; did you mean '=='?",
                    )
                )

        if head_text in ("return", "break", "continue"):
            terminated_at_depth[block_depth] = True

        # 3. Missing semicolon inside functions (suppressed on quiet calls and empty-output statements)
        if config.lint_missing_semicolon and parsed.enclosing_function(head.range.start.line) is not None:
            if head_text not in _STATEMENT_NO_SEMI_HEADS and head_text not in _QUIET_OUTPUT_FUNCTIONS:
                last_tok = stmt[-1]
                if last_tok.kind not in (TokenKind.SEMICOLON, TokenKind.COMMA):
                    # Check if this statement is an assignment or expression that prints output
                    has_equals = any(t.kind == TokenKind.EQUALS for t in stmt)
                    if has_equals:
                        diags.append(
                            types.Diagnostic(
                                range=_to_lsp_range(last_tok.range),
                                severity=types.DiagnosticSeverity.Hint,
                                code="missing-semicolon",
                                source="octave-lsp",
                                message="Add ';' to suppress output inside function.",
                            )
                        )

    return diags


async def compute_diagnostics(
    uri: str,
    text: str,
    workspace: WorkspaceIndex,
    octave: OctaveClient,
    introspector: OctaveIntrospector,
    config: ServerConfig,
) -> list[types.Diagnostic]:
    """Compute full syntax + static analysis diagnostics without executing user scripts."""
    if not config.diagnostics_enabled:
        return []

    entry = workspace.get(uri)
    if entry is None:
        entry = workspace.open_document(uri, text)
    parsed = entry.parse_result

    diagnostics: list[types.Diagnostic] = []

    # Note: Octave's `__parse_file__` evaluates `classdef` property default initializers
    # when registering class metadata, so skip `__parse_file__` on `classdef` files
    # to guarantee we never execute user expressions during diagnostics.
    has_classdef = bool(parsed.classes) or any(
        s[0].kind == TokenKind.IDENT and s[0].text == "classdef"
        for s in _split_logical_lines(parsed.tokens)
    )

    octave_parse_err: str | None = None
    if not has_classdef:
        octave_diags, octave_parse_err = await _run_octave_parse_file(
            text=text,
            doc_path=entry.path,
            octave=octave,
            lines=parsed.lines,
        )
        diagnostics.extend(octave_diags)

    static_syntax = _check_static_syntax(
        parsed=parsed,
        has_octave_parse_error=octave_parse_err is not None,
    )
    # Deduplicate static syntax diagnostics on the exact same line as Octave's parse error
    octave_err_lines = {d.range.start.line for d in diagnostics}
    for diag in static_syntax:
        if diag.range.start.line not in octave_err_lines:
            diagnostics.append(diag)

    # Skip noisy semantic lints when the file currently has syntax errors
    if not diagnostics:
        await introspector.ensure_warmed()
        stmts = _split_statements(parsed.tokens)
        for fn in parsed.functions:
            diagnostics.extend(
                await _analyze_function_semantics(
                    fn, stmts, uri, parsed, workspace, introspector, config
                )
            )
        for cls in parsed.classes:
            for method in cls.methods:
                diagnostics.extend(
                    await _analyze_function_semantics(
                        method, stmts, uri, parsed, workspace, introspector, config
                    )
                )
        diagnostics.extend(_check_lint_patterns(uri, parsed, workspace, config))

    return diagnostics
