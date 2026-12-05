"""Quick fixes and refactoring code actions for GNU Octave."""

from __future__ import annotations

import difflib
import re

from lsprotocol import types

from octave_lsp.introspection import OctaveIntrospector
from octave_lsp.parser import Token, TokenKind, _split_logical_lines
from octave_lsp.workspace import WorkspaceIndex

_OPENER_TO_OCTAVE_END: dict[str, str] = {
    "if": "endif",
    "for": "endfor",
    "parfor": "endparfor",
    "while": "endwhile",
    "switch": "endswitch",
    "try": "end_try_catch",
    "unwind_protect": "end_unwind_protect",
    "function": "endfunction",
    "classdef": "endclassdef",
    "properties": "endproperties",
    "methods": "endmethods",
    "events": "endevents",
    "enumeration": "endenumeration",
}

_BLOCK_OPENERS = frozenset(_OPENER_TO_OCTAVE_END.keys())
_BLOCK_CLOSERS = frozenset(_OPENER_TO_OCTAVE_END.values()) | {"end"}


def _line_delete_range(lines: list[str], line_idx: int) -> types.Range:
    if line_idx + 1 < len(lines):
        return types.Range(
            start=types.Position(line=line_idx, character=0),
            end=types.Position(line=line_idx + 1, character=0),
        )
    if line_idx > 0:
        return types.Range(
            start=types.Position(line=line_idx - 1, character=len(lines[line_idx - 1])),
            end=types.Position(line=line_idx, character=len(lines[line_idx])),
        )
    return types.Range(
        start=types.Position(line=line_idx, character=0),
        end=types.Position(line=line_idx, character=len(lines[line_idx])),
    )


def _extract_diag_code(diag: types.Diagnostic) -> str:
    if diag.code is None:
        return ""
    return str(diag.code)


def provide_code_actions(
    uri: str,
    text: str,
    action_range: types.Range,
    context: types.CodeActionContext,
    workspace: WorkspaceIndex,
    introspector: OctaveIntrospector,
) -> list[types.CodeAction]:
    """Generate diagnostic-driven QuickFixes and cursor-context Refactor actions."""
    entry = workspace.get(uri)
    if entry is None:
        entry = workspace.open_document(uri, text)
    parsed = entry.parse_result
    lines = parsed.lines
    actions: list[types.CodeAction] = []

    # 1. Quick fixes directly tied to incoming diagnostics
    for diag in context.diagnostics:
        code = _extract_diag_code(diag)
        line_idx = diag.range.start.line
        if line_idx < 0 or line_idx >= len(lines):
            continue
        line_text = lines[line_idx]

        if code == "missing-semicolon":
            # Insert ';' right after the diagnostic token end (the last code token on line)
            insert_pos = diag.range.end
            actions.append(
                types.CodeAction(
                    title="Add trailing ';'",
                    kind=types.CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    is_preferred=True,
                    edit=types.WorkspaceEdit(
                        changes={
                            uri: [
                                types.TextEdit(
                                    range=types.Range(start=insert_pos, end=insert_pos),
                                    new_text=";",
                                )
                            ]
                        }
                    ),
                )
            )

        elif code == "assignment-in-condition":
            actions.append(
                types.CodeAction(
                    title="Replace '=' with '=='",
                    kind=types.CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    is_preferred=True,
                    edit=types.WorkspaceEdit(
                        changes={
                            uri: [types.TextEdit(range=diag.range, new_text="==")]
                        }
                    ),
                )
            )

        elif code == "function-name-mismatch" and entry.path is not None:
            stem = entry.path.stem
            actions.append(
                types.CodeAction(
                    title=f"Rename function to '{stem}' to match filename",
                    kind=types.CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    is_preferred=True,
                    edit=types.WorkspaceEdit(
                        changes={
                            uri: [types.TextEdit(range=diag.range, new_text=stem)]
                        }
                    ),
                )
            )

        elif code == "unused-parameter":
            actions.append(
                types.CodeAction(
                    title="Replace unused parameter with '~'",
                    kind=types.CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    is_preferred=True,
                    edit=types.WorkspaceEdit(
                        changes={
                            uri: [types.TextEdit(range=diag.range, new_text="~")]
                        }
                    ),
                )
            )

        elif code == "unused-variable":
            var_name = line_text[diag.range.start.character : diag.range.end.character]
            # If the line is a standalone single-line assignment, offer removing it
            if re.match(rf"^\s*{re.escape(var_name)}\s*=[^=].*$", line_text):
                actions.append(
                    types.CodeAction(
                        title=f"Remove unused assignment '{var_name}'",
                        kind=types.CodeActionKind.QuickFix,
                        diagnostics=[diag],
                        is_preferred=True,
                        edit=types.WorkspaceEdit(
                            changes={
                                uri: [
                                    types.TextEdit(
                                        range=_line_delete_range(lines, line_idx),
                                        new_text="",
                                    )
                                ]
                            }
                        ),
                    )
                )
            if var_name and not var_name.startswith("_"):
                actions.append(
                    types.CodeAction(
                        title=f"Prefix '{var_name}' with '_'",
                        kind=types.CodeActionKind.QuickFix,
                        diagnostics=[diag],
                        edit=types.WorkspaceEdit(
                            changes={
                                uri: [
                                    types.TextEdit(
                                        range=diag.range,
                                        new_text=f"_{var_name}",
                                    )
                                ]
                            }
                        ),
                    )
                )

        elif code == "unreachable-code":
            actions.append(
                types.CodeAction(
                    title="Remove unreachable statement",
                    kind=types.CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    is_preferred=True,
                    edit=types.WorkspaceEdit(
                        changes={
                            uri: [
                                types.TextEdit(
                                    range=_line_delete_range(lines, line_idx),
                                    new_text="",
                                )
                            ]
                        }
                    ),
                )
            )

        elif code == "undefined-function":
            bad_name = line_text[diag.range.start.character : diag.range.end.character]
            if bad_name:
                candidates = list(introspector.catalog.all_functions)
                candidates.extend(fn.name for fn in parsed.all_functions())
                candidates.extend(
                    (e.path.stem if e.path else fn.name)
                    for e, fn in workspace.workspace_functions()
                )
                suggestions = difflib.get_close_matches(
                    bad_name, sorted(set(candidates)), n=3, cutoff=0.65
                )
                for sug in suggestions:
                    actions.append(
                        types.CodeAction(
                            title=f"Replace '{bad_name}' with '{sug}'",
                            kind=types.CodeActionKind.QuickFix,
                            diagnostics=[diag],
                            is_preferred=(sug == suggestions[0]),
                            edit=types.WorkspaceEdit(
                                changes={
                                    uri: [types.TextEdit(range=diag.range, new_text=sug)]
                                }
                            ),
                        )
                    )

    # 2. Refactoring actions based on cursor line
    cursor_line = action_range.start.line
    if 0 <= cursor_line < len(lines):
        # 2a. Convert generic `end` to explicit Octave closer (`endif`, `endfor`, `endfunction`, ...)
        stmts = _split_logical_lines(parsed.tokens)
        block_stack: list[Token] = []
        for stmt in stmts:
            if not stmt or stmt[0].kind != TokenKind.IDENT:
                continue
            head = stmt[0]
            if head.text in _BLOCK_OPENERS:
                block_stack.append(head)
            elif head.text == "end" and block_stack:
                opener = block_stack.pop()
                if head.range.start.line == cursor_line:
                    target_closer = _OPENER_TO_OCTAVE_END.get(opener.text)
                    if target_closer:
                        actions.append(
                            types.CodeAction(
                                title=f"Convert 'end' to '{target_closer}'",
                                kind=types.CodeActionKind.RefactorRewrite,
                                edit=types.WorkspaceEdit(
                                    changes={
                                        uri: [
                                            types.TextEdit(
                                                range=types.Range(
                                                    start=types.Position(
                                                        line=head.range.start.line,
                                                        character=head.range.start.character,
                                                    ),
                                                    end=types.Position(
                                                        line=head.range.end.line,
                                                        character=head.range.end.character,
                                                    ),
                                                ),
                                                new_text=target_closer,
                                            )
                                        ]
                                    }
                                ),
                            )
                        )
            elif head.text in _BLOCK_CLOSERS and block_stack:
                block_stack.pop()

        # 2b. Add function documentation template when cursor is on an undocumented function header
        for fn in parsed.all_functions():
            if fn.range.start.line == cursor_line and not fn.doc_comment:
                indent = re.match(r"^(\s*)", lines[cursor_line]).group(1)  # type: ignore[union-attr]
                doc_lines = [
                    f"{indent}% {fn.name.upper()} Summary of {fn.name}.",
                    f"{indent}%",
                    f"{indent}% Usage: {fn.signature_text}",
                ]
                for p in fn.params:
                    doc_lines.append(f"{indent}%   {p}: ")
                doc_block = "\n".join(doc_lines) + "\n"
                actions.append(
                    types.CodeAction(
                        title=f"Add documentation comment for '{fn.name}'",
                        kind=types.CodeActionKind.Refactor,
                        edit=types.WorkspaceEdit(
                            changes={
                                uri: [
                                    types.TextEdit(
                                        range=types.Range(
                                            start=types.Position(line=cursor_line, character=0),
                                            end=types.Position(line=cursor_line, character=0),
                                        ),
                                        new_text=doc_block,
                                    )
                                ]
                            }
                        ),
                    )
                )
                break

    return actions
