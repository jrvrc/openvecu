#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 jrvrc
"""Replace verbatim datasheet quotations in a timing/behavior description by hashed page references.

usage: redact_sources.py model.toml datasheet.txt output.toml

Works on both timing TOMLs and behavior.toml files (any `source = "..."` or
`sources = [...]` line, including nested `[peripheral.<NAME>]` sections).

The datasheet2timing agent writes verbatim quotations in its sources so that they can be
checked against the datasheet text. To distribute a description without reproducing the
vendor's text, every quoted fragment in a `source`, `sources` array or `default_source`
field is replaced by

    [p.<PDF page> #<hash> ...]

where each hash identifies one piece of the quotation (pieces are separated by "..."), and
<PDF page> is the page of the datasheet text on which the piece was found (the cited page if
the source names one, otherwise the first page containing it). scripts/check_sources.py
verifies such references against the datasheet text. The rest of the source string (page
citations, the agent's own explanations) is kept. Exits with status 1 if a quotation cannot be
found, and writes nothing in that case.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from check_sources import QUOTE_RE, norm, piece_hash, pieces, split_pages  # noqa: E402

CITE_RE = re.compile(r"PDF PAGE (\d+)", re.I)
STR_RE = re.compile(r'"(?:\\.|[^"\\])*"')


def locate(piece, npages, cited):
    """Page on which `piece` occurs: the cited one if it matches, else the first match."""
    if cited in npages and piece in npages[cited]:
        return cited
    for n in sorted(npages):
        if piece in npages[n]:
            return n
    return None


def redact_inner(inner, npages, failures):
    cited_m = CITE_RE.search(inner)
    cited = int(cited_m.group(1)) if cited_m else None
    count = 0

    def repl(m):
        nonlocal count
        count += 1
        frag = m.group(1) or m.group(2)
        found = {}
        for piece in pieces(frag):
            page = locate(piece, npages, cited)
            if page is None:
                failures.append(piece)
                return m.group(0)
            found.setdefault(page, []).append(piece_hash(piece))
        return " ".join(f"[p.{p} " + " ".join("#" + h for h in hs) + "]" for p, hs in sorted(found.items()))

    return QUOTE_RE.sub(repl, inner), count


def redact_line(line, npages):
    """`line` is `key = "<string>"`; only the string content is searched for quotations."""
    key, sep, value = line.partition("=")
    value = value.strip()
    if not sep or len(value) < 2 or value[0] != '"' or value[-1] != '"':
        return line, [], 0
    inner = value[1:-1]
    failures = []
    new_inner, count = redact_inner(inner, npages, failures)
    return f'{key.rstrip()} = "{new_inner}"', failures, count


def redact_array_line(line, npages):
    """Redact every double-quoted string in a `sources = [...]` array line."""
    failures = []
    count = 0

    def repl(m):
        nonlocal count
        inner = m.group(0)[1:-1]
        new_inner, n = redact_inner(inner, npages, failures)
        count += n
        return '"' + new_inner + '"'

    out = STR_RE.sub(repl, line)
    return out, failures, count


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    model_path, ds_path, out_path = sys.argv[1:]
    npages = {n: norm(t) for n, t in split_pages(open(ds_path, encoding="utf-8").read()).items()}
    out, bad, n_quotes = [], [], 0
    lines = open(model_path, encoding="utf-8").read().split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if re.match(r"\s*(default_)?source\s*=", line):
            newline, failures, n = redact_line(line, npages)
            n_quotes += n
            bad += failures
            out.append(newline)
            i += 1
        elif re.match(r"\s*sources\s*=\s*\[", line):
            # Redact single-line and multi-line arrays without reformatting them.
            block = [line]
            depth = line.count("[") - line.count("]")
            while depth > 0 and i + 1 < len(lines):
                i += 1
                block.append(lines[i])
                # Count brackets outside quoted strings approximately: source
                # arrays contain prose, rarely brackets; strip strings first.
                stripped = STR_RE.sub('""', lines[i])
                depth += stripped.count("[") - stripped.count("]")
            for bl in block:
                newline, failures, n = redact_array_line(bl, npages)
                n_quotes += n
                bad += failures
                out.append(newline)
            i += 1
        else:
            out.append(line)
            i += 1
    if bad:
        for piece in bad:
            print(f"cannot locate quoted piece in the datasheet text: {piece!r}", file=sys.stderr)
        sys.exit(1)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out))
    print(f"redact_sources: {n_quotes} quotations replaced by page references -> {out_path}")


if __name__ == "__main__":
    main()
