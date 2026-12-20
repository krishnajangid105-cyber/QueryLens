from __future__ import annotations

import hashlib
import re

_SIMPLE = re.compile(r"^[a-z_][a-z0-9_$]*$")


def quote_ident(name: str) -> str:
    """Quote an identifier only when needed."""
    return name if _SIMPLE.match(name) else '"' + name.replace('"', '""') + '"'


def qualified(schema: str | None, name: str) -> str:
    return f"{quote_ident(schema)}.{quote_ident(name)}" if schema else quote_ident(name)


def short_hash(text: str, n: int = 8) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:n]


def split_statements(text: str) -> list[str]:
    """Split a SQL script on top-level semicolons (aware of quotes and comments)."""
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(text)
    quote: str | None = None
    while i < n:
        ch = text[i]
        nxt = text[i : i + 2]
        if quote:
            buf.append(ch)
            if ch == quote:
                if text[i + 1 : i + 2] == quote:  # escaped quote
                    buf.append(quote)
                    i += 1
                else:
                    quote = None
        elif nxt == "--":
            j = text.find("\n", i)
            j = n if j == -1 else j
            i = j
            continue
        elif nxt == "/*":
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
            continue
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def fmt_bytes(n: float | int | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)
