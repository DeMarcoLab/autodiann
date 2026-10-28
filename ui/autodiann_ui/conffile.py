"""Write form values into autodiann.conf text, keeping its comments and layout.

Only lines whose value actually changes are rewritten; keys the text does not
have are appended at the end. Parsing mirrors conf_schema.py on the cluster.
"""

import re
import shlex

_ASSIGN = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_SAFE = re.compile(r"^[A-Za-z0-9_@%+=:,./~-]*$")


def split_inline_comment(rhs):
    """(value part, rest) where rest is the whitespace + '# comment', if any."""
    quote = None
    for i, c in enumerate(rhs):
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or rhs[i - 1].isspace()):
            value = rhs[:i].rstrip()
            return value, rhs[len(value):]
    return rhs.rstrip(), ""


def shell_value(raw):
    try:
        return " ".join(shlex.split(raw))
    except ValueError:
        return raw.strip("'\"")


def shell_quote(value):
    """Quote a value for a KEY=VALUE line in the style of autodiann.conf."""
    if value == "":
        return '""'
    if _SAFE.match(value) and not value.startswith("~"):
        return value
    if not re.search(r'["\\$`]', value):
        return f'"{value}"'
    return "'" + value.replace("'", "'\\''") + "'"


def parse(text):
    values = {}
    for line in text.splitlines():
        m = _ASSIGN.match(line)
        if m:
            values[m.group(2)] = shell_value(split_inline_comment(m.group(3))[0])
    return values


def migrate(text, renamed):
    """text with renamed settings ({old: {"key": new, "invert": bool}}, from
    the schema) written under their new key. An old key is dropped when the
    text also sets the new one, which then applies."""
    present = set(parse(text))
    lines = []
    for line in text.splitlines():
        m = _ASSIGN.match(line)
        r = renamed.get(m.group(2)) if m else None
        if r is None:
            lines.append(line)
            continue
        if r["key"] in present:
            continue
        indent, _, rhs = m.groups()
        raw, rest = split_inline_comment(rhs)
        value = shell_value(raw)
        if r.get("invert") and value in ("true", "false"):
            value = "false" if value == "true" else "true"
        lines.append(f"{indent}{r['key']}={shell_quote(value)}{rest}")
        present.add(r["key"])
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def render(text, values):
    """text with each KEY in values set to values[KEY]."""
    lines = text.splitlines()
    seen = set()
    for i, line in enumerate(lines):
        m = _ASSIGN.match(line)
        if not m or m.group(2) not in values:
            continue
        indent, key, rhs = m.groups()
        seen.add(key)
        raw, rest = split_inline_comment(rhs)
        new = str(values[key])
        if shell_value(raw) != new:
            lines[i] = f"{indent}{key}={shell_quote(new)}{rest}"
    missing = [k for k in values if k not in seen]
    if missing:
        lines += ["", "# Added by autodiann-ui"]
        lines += [f"{k}={shell_quote(str(values[k]))}" for k in missing]
    return "\n".join(lines) + "\n"
