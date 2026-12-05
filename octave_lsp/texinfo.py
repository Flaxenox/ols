"""Texinfo parser and Markdown renderer for GNU Octave documentation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ParsedSignature:
    """Structured function signature extracted from Octave Texinfo @deftypefn lines."""

    label: str
    name: str
    returns: str
    parameters: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ParsedHelp:
    """Structured help entry parsed from Octave get_help_text output."""

    name: str
    signatures: list[ParsedSignature]
    markdown: str
    summary: str
    see_also: list[str] = field(default_factory=list)


_DEFTYPEFN_RE = re.compile(
    r"^\s*@deftypefnx?\s+\{([^}]*)\}\s+\{([^}]*)\}\s+(.+?)\s*$"
)
_VAR_RE = re.compile(r"@var\{([^}]*)\}")
_BRACE_MACRO_RE = re.compile(
    r"@(?:code|qcode|samp|file|env|option|kbd|command|cite|emph|strong|dfn|asis|w)\{([^}]*)\}"
)


def _clean_texinfo_inline(text: str) -> str:
    """Convert inline Texinfo macros (@var, @code, @dots, etc.) to readable plain text."""
    text = text.replace("@dots{}", "...")
    text = text.replace("@@", "@").replace("@{", "{").replace("@}", "}")
    # Expand nested inline macros iteratively
    for _ in range(4):
        updated = _VAR_RE.sub(r"\1", text)
        updated = _BRACE_MACRO_RE.sub(r"\1", updated)
        if updated == text:
            break
        text = updated
    return re.sub(r"\s+", " ", text).strip()


def _texinfo_inline_to_markdown(text: str) -> str:
    """Convert inline Texinfo macros to Markdown formatting."""
    text = text.replace("@dots{}", "`...`")
    text = text.replace("@@", "@").replace("@{", "{").replace("@}", "}")
    text = re.sub(r"@xref\{([^}]*)\}", r"see `\1`", text)
    text = re.sub(r"@pxref\{([^}]*)\}", r"see `\1`", text)
    text = re.sub(r"@ref\{([^}]*)\}", r"`\1`", text)
    text = re.sub(r"@url\{([^}]*)\}", r"<\1>", text)
    for _ in range(4):
        updated = _VAR_RE.sub(r"`\1`", text)
        updated = re.sub(r"@(?:code|qcode|samp|file|env|option|kbd|command)\{([^}]*)\}", r"`\1`", updated)
        updated = re.sub(r"@(?:emph|cite)\{([^}]*)\}", r"*\1*", updated)
        updated = re.sub(r"@(?:strong|dfn)\{([^}]*)\}", r"**\1**", updated)
        updated = re.sub(r"@(?:asis|w)\{([^}]*)\}", r"\1", updated)
        if updated == text:
            break
        text = updated
    return text


def _split_signature_parameters(arg_str: str) -> list[str]:
    """Split an argument list string into individual parameter labels."""
    params: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in arg_str:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            item = "".join(cur).strip()
            if item:
                params.append(item)
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        params.append(tail)
    return params


def parse_deftypefn_line(line: str, fallback_name: str = "") -> ParsedSignature | None:
    """Parse a single `@deftypefn` or `@deftypefnx` line into a ParsedSignature."""
    match = _DEFTYPEFN_RE.match(line)
    if not match:
        return None

    returns_raw = _clean_texinfo_inline(match.group(2))
    call_raw = _clean_texinfo_inline(match.group(3))

    # Extract function name and parenthesized parameters if present
    call_match = re.match(r"^([A-Za-z_]\w*)\s*\((.*)\)\s*$", call_raw)
    if call_match:
        fn_name = call_match.group(1)
        params = _split_signature_parameters(call_match.group(2))
    else:
        fn_name = fallback_name or call_raw.split()[0] if call_raw else fallback_name
        params = []

    if returns_raw:
        if not returns_raw.endswith("="):
            label = f"{returns_raw} = {call_raw}"
        else:
            label = f"{returns_raw} {call_raw}"
    else:
        label = call_raw

    return ParsedSignature(
        label=label.strip(),
        name=fn_name,
        returns=returns_raw.rstrip("= ").strip(),
        parameters=params,
    )


def parse_octave_help(name: str, raw_text: str, fmt: str = "texinfo") -> ParsedHelp:
    """Convert raw output of Octave `get_help_text` into signatures and Markdown."""
    if not raw_text.strip():
        return ParsedHelp(name=name, signatures=[], markdown="", summary="")

    if fmt != "texinfo":
        cleaned = raw_text.strip()
        first_para = cleaned.split("\n\n", 1)[0].strip()
        return ParsedHelp(
            name=name,
            signatures=[],
            markdown=cleaned,
            summary=first_para.splitlines()[0] if first_para else "",
        )

    signatures: list[ParsedSignature] = []
    body_lines: list[str] = []
    see_also: list[str] = []

    in_example = False
    skip_tex_block = False

    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()

        if stripped.startswith("@tex"):
            skip_tex_block = True
            continue
        if stripped.startswith("@end tex"):
            skip_tex_block = False
            continue
        if skip_tex_block:
            continue

        if stripped.startswith("@ifnottex") or stripped.startswith("@end ifnottex"):
            continue
        if stripped.startswith("@ifinfo") or stripped.startswith("@end ifinfo"):
            continue
        if stripped.startswith("@group") or stripped.startswith("@end group"):
            continue
        if stripped.startswith("@c ") or stripped == "@c":
            continue

        sig = parse_deftypefn_line(raw_line, fallback_name=name)
        if sig is not None:
            signatures.append(sig)
            continue

        if stripped == "@end deftypefn" or stripped == "@end deftypefnx":
            continue

        if stripped.startswith("@example"):
            in_example = True
            body_lines.append("```octave")
            continue
        if stripped.startswith("@end example"):
            in_example = False
            body_lines.append("```")
            continue

        if in_example:
            if stripped.startswith("@xresult{}"):
                body_lines.append(raw_line.replace("@xresult{}", "=>"))
            else:
                body_lines.append(raw_line)
            continue

        if stripped.startswith("@seealso{"):
            m = re.match(r"@seealso\{([^}]*)\}", stripped)
            if m:
                see_also.extend(
                    item.strip() for item in m.group(1).split(",") if item.strip()
                )
            continue

        if stripped.startswith("@table") or stripped.startswith("@itemize"):
            continue
        if stripped.startswith("@end table") or stripped.startswith("@end itemize"):
            continue
        if stripped.startswith("@itemx "):
            item_val = _texinfo_inline_to_markdown(stripped[7:].strip())
            body_lines.append(f"- `{item_val}`")
            continue
        if stripped.startswith("@item "):
            item_val = _texinfo_inline_to_markdown(stripped[6:].strip())
            body_lines.append(f"- **{item_val}**")
            continue
        if stripped == "@item":
            body_lines.append("- ")
            continue
        if stripped.startswith("@noindent"):
            continue

        md_line = _texinfo_inline_to_markdown(raw_line.strip())
        body_lines.append(md_line)

    body_md = "\n".join(body_lines).strip()
    body_md = re.sub(r"\n{3,}", "\n\n", body_md)

    sections: list[str] = []
    if signatures:
        sig_block = "\n".join(s.label for s in signatures)
        sections.append(f"```octave\n{sig_block}\n```")
    if body_md:
        sections.append(body_md)
    if see_also:
        sections.append("**See also:** " + ", ".join(f"`{s}`" for s in see_also))

    full_md = "\n\n".join(sections)

    # First sentence / non-empty paragraph line as concise summary
    summary = ""
    for line in body_md.splitlines():
        s = line.strip()
        if s and not s.startswith("```"):
            summary = s
            break

    return ParsedHelp(
        name=name,
        signatures=signatures,
        markdown=full_md,
        summary=summary,
        see_also=see_also,
    )
