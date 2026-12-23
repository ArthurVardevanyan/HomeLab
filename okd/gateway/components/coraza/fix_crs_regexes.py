#!/usr/bin/env python3
"""Escape bare '{' inside @rx regex operands of the generated CRS RuleSources.

Why
---
envoy-coraza (coraza-rs) compiles every @rx operand with Rust's `regex` crate,
which rejects a `{` that does not form a valid counted repetition (`{n}`,
`{n,}`, `{n,m}`). The operator's admission-time validation uses Go's `regexp`,
which treats such a `{` as a literal — so a RuleSource with e.g. the shellshock
pattern `^\\(\\s*\\)\\s+{` is ACCEPTED at admission but then NACKed by Envoy over
ECDS, leaving the WAF silently not inspecting traffic. Upstream OWASP CRS fixed
several of these regexes for coraza compatibility; this pass keeps the vendored
rules loadable regardless of which source (wasm/crs) they are regenerated from.

What it changes
---------------
Within each `@rx <pattern>` operand it escapes a `{` with `\\{` only when that
brace is:
  - not already escaped (`\\{`),
  - not inside a character class (`[...]`), where `{` is already a literal,
  - not part of a counted repetition (`{n}`, `{n,}`, `{n,m}`), and
  - not part of a `\\x{..}` / `\\p{..}` / `\\P{..}` hex/Unicode escape.

A lone `}` is left untouched (a literal in Rust regex). The transform is
idempotent and a no-op on patterns that are already valid.

Usage: fix_crs_regexes.py <rules-dir>   (processes <rules-dir>/**/rulesource.yaml)
"""

import re
import sys
from pathlib import Path

# A counted repetition form: {n}, {n,}, {n,m} (also matches {,m} / {}).
VALID_REP = re.compile(r"\{\d*,?\d*\}")

# Braced escapes whose '{' must NOT be escaped.
BRACED_ESCAPES = "xpP"  # \x{..} \p{..} \P{..}


def escape_braces(pattern: str) -> str:
    out = []
    i = 0
    n = len(pattern)
    in_class = False
    while i < n:
        c = pattern[i]
        if c == "\\" and i + 1 < n:
            nxt = pattern[i + 1]
            if nxt in BRACED_ESCAPES and i + 2 < n and pattern[i + 2] == "{":
                # \x{...} / \p{...} / \P{...}: copy through the matching '}'.
                j = i + 3
                depth = 1
                while j < n and depth > 0:
                    if pattern[j] == "{":
                        depth += 1
                    elif pattern[j] == "}":
                        depth -= 1
                    j += 1
                out.append(pattern[i:j])
                i = j
                continue
            # Any other escape sequence: copy both characters verbatim.
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
            out.append(c)
            i += 1
            continue
        if c == "[":
            in_class = True
            out.append(c)
            i += 1
            continue
        if c == "{":
            m = VALID_REP.match(pattern, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
            out.append("\\{")  # bare literal brace -> escape it
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def fix_line(line: str) -> str:
    """Escape bare braces in the @rx operand of a single SecRule line."""
    idx = line.find("@rx ")
    if idx <= 0:
        return line
    quote = line[idx - 1]
    if quote not in "\"'":
        return line
    body = line[idx + 4 :]
    chars = []
    i = 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            chars.append(body[i : i + 2])
            i += 2
            continue
        if c == quote:
            break
        chars.append(c)
        i += 1
    pattern = "".join(chars)
    fixed = escape_braces(pattern)
    if fixed == pattern:
        return line
    consumed = idx + 4 + sum(len(x) for x in chars)
    return line[:idx + 4] + fixed + line[consumed:]


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <rules-dir>", file=sys.stderr)
        return 2
    root = Path(sys.argv[1])
    changed = 0
    for f in sorted(root.rglob("rulesource.yaml")):
        text = f.read_text()
        lines = text.splitlines(keepends=True)
        out = [fix_line(ln) for ln in lines]
        new = "".join(out)
        if new != text:
            f.write_text(new)
            changed += 1
            print(f"fixed braces: {f.relative_to(root)}")
    print(f"{changed} rulesource.yaml file(s) updated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())