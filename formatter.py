"""Whitespace-only formatter for Tonel (.st) files.

    format_text(text)              -> formatted text (whole file)
    format_range(text, start, end) -> text with only the chunks overlapping [start, end) formatted

Safety rules (this rewrites teammates' code on save, and Squeak must still load it):

* Only whitespace between tokens is changed. Every formatted chunk is re-lexed
  (Smalltalk mode for method bodies, STON mode for definitions/metadata, comments
  included) and compared token by token with the original; on any mismatch the chunk
  is left exactly as it was. The whole file is checked once more at the end.
* Chunks with parse errors are never touched. Errors outside any chunk -> nothing is touched.
* Idempotent: format(format(x)) == format(x).

Layout (what Git-S writes): `Class {` / one `#key : value` per line / `}`, lists one item
per line, method metadata `{ ... }` directly followed by the header `Foo >> bar: a [`,
exactly one blank line between chunks, one trailing newline, class comment kept verbatim.

Method bodies keep the user's line breaks; each line is re-indented with tabs:
1 inside the method, +1 inside every bracket opened on an earlier line (relative to
the line that opened it), +1 for a line continuing a statement (keyword/cascade lines),
and a line starting with a closer gets the indentation of the line that opened it.
Lines starting inside a multi-line string or comment are kept byte for byte. Blank
lines before the method's `]` are dropped, runs of blank lines collapse to one (so one
blank line after `[` survives, as in Squeak's method template).

Spacing between tokens on the same line: one space around `:=`, binary operators and
after keywords, `^ x`, no space before `.`/`;`, one after them, `(x)` hugs its contents,
`| a b |`, `[ :x | ... ]`. Block brackets: a block gets one space inside its brackets
(`[ x ]`) if it has parameters or the user already put whitespace after `[` or before
`]` on the same line; otherwise it stays tight (`[x]`). Negative literals (`-1`, `3 - -1`)
are never split. Inside literal arrays `#( )`, byte arrays `#[ ]`, pragmas `< >` and
around comments the user's spacing is kept, only runs of spaces collapse to one.
"""
from __future__ import annotations

import bisect
import difflib
import os
import re
import sys

from tonel import ERROR, Lexer, Tok, parse_tonel

# `[:x | x]` -> `[ :x | x ]`. Set to False to treat parameter blocks like any other
# block (tight unless the user wrote spaces).
SPACE_PARAM_BLOCKS = True

OPERAND_END = frozenset(('ident', 'number', 'string', 'char', 'symbol', ')', ']', '}'))


class Unformattable(Exception):
    pass


# --------------------------------------------------------------------------- lexing


class _CLexer(Lexer):
    """tonel.Lexer that also reports comments (as Tok('comment', ...))."""

    def __init__(self, text: str, ston: bool):
        super().__init__(text, 0, [], ston)
        self.comments: list[Tok] = []

    def _skip(self, p: int) -> int:
        t, n = self.text, len(self.text)
        while p < n:
            c = t[p]
            if c.isspace():
                p += 1
            elif c == '"':
                q = t.find('"', p + 1)
                if q < 0:
                    self.diags.append(('Unterminated comment', p))
                    self.comments.append(Tok('comment', t[p:], p, n))
                    return n
                self.comments.append(Tok('comment', t[p:q + 1], p, q + 1))
                p = q + 1
            else:
                break
        return p


def lex(text: str, ston: bool) -> tuple[list[Tok], list]:
    """All tokens and comments of `text` in source order, plus the lexer's diagnostics."""
    lx = _CLexer(text, ston)
    out: list[Tok] = []
    scan = lx._scan  # what next() does, minus the peek bookkeeping
    while True:
        t = scan()
        if lx.comments:
            out.extend(lx.comments)
            lx.comments.clear()
        if t.kind == 'eof':
            return out, lx.diags
        out.append(t)


def signature(text: str, ston: bool) -> list:
    toks, diags = lex(text, ston)
    return [(t.kind, t.value) for t in toks] + [('diags', len(diags))]


def same_tokens(a: str, b: str, ston: bool) -> bool:
    return signature(a, ston) == signature(b, ston)


# --------------------------------------------------------------------------- STON


def _ston_value(src: str, toks: list[Tok], i: int, ind: int, out: list[str]) -> int:
    t = toks[i]
    k = t.kind
    if k == '{' and t.value == '{':
        return _ston_map(src, toks, i, ind, out)
    if k == '[':
        return _ston_list(src, toks, i, ind, out)
    if k in ('symbol', 'string', 'number'):
        out.append(t.value)
        return i + 1
    if k == 'ident' and t.value in ('true', 'false', 'nil'):
        out.append(t.value)
        return i + 1
    nxt = toks[i + 1] if i + 1 < len(toks) else None
    if k == 'binary' and t.value in ('-', '@') and nxt is not None and nxt.kind == 'number' \
            and nxt.start == t.end:
        out.append(t.value + nxt.value)
        return i + 2
    if k == 'ident' and nxt is not None and nxt.value in ('{', '['):  # tagged: Point[1,2]
        out.append(t.value + (' ' if src[t.end:nxt.start] else ''))
        return _ston_value(src, toks, i + 1, ind, out)
    raise Unformattable(f'unexpected STON token {t.value!r}')


def _ston_map(src: str, toks: list[Tok], i: int, ind: int, out: list[str]) -> int:
    i += 1
    if toks[i].kind == '}':
        out.append('{ }')
        return i + 1
    out.append('{\n')
    pad = '\t' * (ind + 1)
    while True:
        key = toks[i]
        if key.kind not in ('symbol', 'string', 'ident', 'keyword'):
            raise Unformattable('bad STON key')
        out.append(pad)
        if key.value.endswith(':') and key.kind in ('symbol', 'keyword') and toks[i + 1].kind != ':':
            out.append(key.value + ' ')
            i += 1
        else:
            if toks[i + 1].kind != ':':
                raise Unformattable("expected ':'")
            out.append(key.value + ' : ')
            i += 2
        i = _ston_value(src, toks, i, ind + 1, out)
        sep = toks[i]
        if sep.kind == 'binary' and sep.value == ',' and toks[i + 1].kind != '}':
            out.append(',\n')
            i += 1
        elif sep.kind == '}':
            out.append('\n' + '\t' * ind + '}')
            return i + 1
        else:
            raise Unformattable("expected ',' or '}'")


def _ston_list(src: str, toks: list[Tok], i: int, ind: int, out: list[str]) -> int:
    i += 1
    if toks[i].kind == ']':
        out.append('[ ]')
        return i + 1
    out.append('[\n')
    pad = '\t' * (ind + 1)
    while True:
        out.append(pad)
        i = _ston_value(src, toks, i, ind + 1, out)
        sep = toks[i]
        if sep.kind == 'binary' and sep.value == ',' and toks[i + 1].kind != ']':
            out.append(',\n')
            i += 1
        elif sep.kind == ']':
            out.append('\n' + '\t' * ind + ']')
            return i + 1
        else:
            raise Unformattable("expected ',' or ']'")


def _ston_toks(src: str) -> list[Tok]:
    toks, diags = lex(src, ston=True)
    if diags or any(t.kind == 'comment' for t in toks):
        raise Unformattable('comments or lexer errors in STON')
    toks.append(Tok('eof', '', len(src), len(src)))
    return toks


def format_definition(src: str) -> str:
    """`Class { ... }` (or Extension/Trait/Package), nothing else in src."""
    toks = _ston_toks(src)
    if len(toks) < 3 or toks[0].kind != 'ident' or toks[1].kind != '{':
        raise Unformattable('not a definition')
    out = [toks[0].value, ' ']
    i = _ston_map(src, toks, 1, 0, out)
    if toks[i].kind != 'eof':
        raise Unformattable('text after definition')
    return ''.join(out)


def format_metadata(src: str) -> str:
    toks = _ston_toks(src)
    out: list[str] = []
    i = _ston_map(src, toks, 0, 0, out)
    if toks[i].kind != 'eof':
        raise Unformattable('text after metadata')
    return ''.join(out)


def _metadata_end(text: str, start: int, limit: int) -> int:
    """End offset of the `{ ... }` metadata map starting at `start`."""
    lx = Lexer(text, start, [], ston=True)
    depth = 0
    while True:
        t = lx.next()
        if t.kind == 'eof' or t.start >= limit:
            raise Unformattable('metadata not closed')
        if t.kind in ('{', '['):
            depth += 1
        elif t.kind in ('}', ']'):
            depth -= 1
            if depth == 0:
                return t.end


# --------------------------------------------------------------------------- methods


class _Frame:
    __slots__ = ('kind', 'indent', 'stmt')

    def __init__(self, kind: str, indent: int):
        self.kind, self.indent, self.stmt = kind, indent, False


_OPEN_KIND = {'[': 'block', '(': 'paren', '{': 'brace', 'litarray': 'lit', 'bytearray': 'lit'}
_CLOSES = {']': 'block', ')': 'paren', '}': 'brace'}


def _annotate(src: str, items: list[Tok], h: int):
    """Structural pass over a method's items (h = index of the method's '[').

    Returns per item: role, mirror (keep the user's spacing before it), spaced (block
    brackets), neg (a '-' that is the sign of a negative literal), in_decl."""
    n = len(items)
    role = ['tok'] * n
    mirror = [False] * n
    spaced = [False] * n
    neg = [False] * n
    in_decl = [False] * n
    role[h] = 'open'
    spaced[h] = True
    # frame: [kind, open index, decl_ok, has_params]
    stack = [['method', h, True, False]]
    mode = None  # temps | pragma | params
    prev_sig = h

    def next_sig(i):
        j = i + 1
        while j < n and items[j].kind == 'comment':
            j += 1
        return items[j] if j < n else None

    i = h + 1
    while i < n:
        t = items[i]
        k = t.kind
        if k == 'comment':
            role[i] = 'comment'
            mirror[i] = stack[-1][0] == 'lit' or mode == 'pragma'
            i += 1
            continue
        f = stack[-1]
        if f[0] == 'lit':
            mirror[i] = True
            in_decl[i] = mode is not None
            if k in ('litarray', '(', 'bytearray', '['):
                role[i] = 'open'
                stack.append(['lit', i, False, False])
            elif k in (')', ']'):
                role[i] = 'close'
                stack.pop()
            else:
                role[i] = 'decl'
            prev_sig = i
            i += 1
            continue
        if mode == 'pragma':
            mirror[i] = True
            in_decl[i] = True
            if k == 'binary' and t.value.startswith('>'):
                role[i] = 'dend'
                mode = None
            elif k in ('litarray', 'bytearray'):
                role[i] = 'open'
                stack.append(['lit', i, False, False])
            elif k in ('(', ')', '[', ']', '{', '}'):
                raise Unformattable('bracket in pragma')
            else:
                role[i] = 'decl'
            prev_sig = i
            i += 1
            continue
        if mode == 'temps':
            in_decl[i] = True
            if k == 'binary' and t.value == '|':
                role[i] = 'dend'
                mode = None
            elif k == 'ident':
                role[i] = 'decl'
            else:
                raise Unformattable('bad temporaries')
            prev_sig = i
            i += 1
            continue
        if mode == 'params':
            if k in (':', 'ident'):
                role[i] = 'decl'
                prev_sig = i
                i += 1
                continue
            if k == 'binary' and t.value == '|':
                role[i] = 'decl'
                mode = None
                prev_sig = i
                i += 1
                continue
            if k == 'binary' and t.value == '||':
                role[i] = 'dstart'
                mode = 'temps'
                prev_sig = i
                i += 1
                continue
            if k != ']':
                raise Unformattable('bad block parameters')
            mode = None
        # ordinary code
        if f[2]:  # declarations still allowed (start of method/block)
            if k == 'binary' and t.value == '|':
                role[i] = 'dstart'
                in_decl[i] = True
                mode = 'temps'
                prev_sig = i
                i += 1
                continue
            if k == 'binary' and t.value == '||':
                role[i] = 'decl'
                prev_sig = i
                i += 1
                continue
            nx = next_sig(i)
            if f[0] == 'method' and k == 'binary' and t.value == '<' and nx is not None \
                    and nx.kind in ('keyword', 'ident'):
                role[i] = 'dstart'
                in_decl[i] = True
                mode = 'pragma'
                prev_sig = i
                i += 1
                continue
        if k in _OPEN_KIND:
            f[2] = False
            role[i] = 'open'
            kind = _OPEN_KIND[k]
            stack.append([kind, i, kind == 'block', False])
            if kind == 'block':
                nx = next_sig(i)
                if nx is not None and nx.kind == ':':
                    mode = 'params'
                    stack[-1][3] = True
        elif k in _CLOSES:
            if f[0] == 'method':
                if k != ']' or i != n - 1:
                    raise Unformattable('unbalanced brackets')
            elif f[0] != _CLOSES[k]:
                raise Unformattable('unbalanced brackets')
            role[i] = 'close'
            o = f[1]
            if f[0] == 'block':
                if f[3] and SPACE_PARAM_BLOCKS:
                    sp = True
                else:
                    sp = False
                    if o + 1 != i:
                        g = src[items[o].end:items[o + 1].start]
                        sp = sp or (g != '' and '\n' not in g)
                        g = src[items[i - 1].end:t.start]
                        sp = sp or (g != '' and '\n' not in g)
                spaced[o] = spaced[i] = sp
            elif f[0] == 'method':
                spaced[i] = True
            stack.pop()
        elif k == '.':
            role[i] = 'end'
            f[2] = False
        elif k == 'eof' or k == 'error':
            raise Unformattable('bad token')
        else:
            f[2] = False
            if k == 'binary' and t.value == '-' and i + 1 < n and items[i + 1].kind == 'number' \
                    and items[i + 1].start == t.end and items[prev_sig].kind not in OPERAND_END:
                neg[i] = True
        prev_sig = i
        i += 1
    if stack or mode is not None:
        raise Unformattable('unbalanced method')
    return role, mirror, spaced, neg, in_decl


def _sep(src: str, items: list[Tok], j: int, mirror, spaced, neg) -> str:
    a, b = items[j - 1], items[j]
    gap = src[a.end:b.start]
    if mirror[j] or a.kind == 'comment' or b.kind == 'comment':
        return ' ' if gap else ''
    ak, bk = a.kind, b.kind
    if bk in ('.', ';', ')'):
        return ''
    if bk == ']':
        if ak == '[':
            return ' ' if gap else ''
        return ' ' if spaced[j] else ''
    if bk == '}' or ak == '{':
        return ' ' if gap else ''
    if ak in ('.', ';', '^'):
        return ' '
    if ak == '(' or ak == ':' or neg[j - 1]:
        return ''
    if ak == '[':
        return ' ' if spaced[j - 1] else ''
    return ' '


def format_method(src: str, items: list[Tok] | None = None) -> str:
    """`Foo >> bar [ ... ]` (header + body, no metadata). `items`: lex(src, False)[0] if known."""
    diags = []
    if items is None:
        items, diags = lex(src, ston=False)
    if diags:
        raise Unformattable('lexer errors')
    h = next((i for i, t in enumerate(items) if t.kind == '['), None)
    if h is None or not items or items[-1].kind != ']' or items[-1].end != len(src.rstrip()):
        raise Unformattable('no method body')
    if any(t.kind == 'comment' for t in items[:h]):
        raise Unformattable('comment in method header')
    role, mirror, spaced, neg, in_decl = _annotate(src, items, h)
    n = len(items)

    starts = [0] + [m.end() for m in re.finditer('\n', src)]
    line_of = [bisect.bisect_right(starts, t.start) - 1 for t in items]
    raw: set[int] = set()
    for idx, t in enumerate(items):
        if '\n' in t.value:
            raw.update(range(line_of[idx] + 1, bisect.bisect_right(starts, t.end - 1)))

    def text_of(t: Tok) -> str:
        v = t.value
        p = v.find('\n')
        return v if p < 0 else v[:p]

    stack: list[_Frame] = []
    decl_open = False
    rows: list[str | None] = []

    eff = 0  # indentation of the current row, lowered by closers on it (`a ] ifFalse: [`)

    def process(i: int) -> None:
        nonlocal decl_open, eff
        r = role[i]
        if r == 'open':
            if i == h:
                stack.append(_Frame('method', 0))
                return
            f = stack[-1]
            if f.kind in ('lit', 'paren') or in_decl[i]:
                would_be = f.indent + 1
            else:
                would_be = f.indent + 1 + (1 if f.stmt else 0)
                f.stmt = True
            stack.append(_Frame(_OPEN_KIND[items[i].kind], min(eff, would_be)))
        elif r == 'close':
            eff = min(eff, stack.pop().indent)
        elif r == 'end':
            stack[-1].stmt = False
        elif r == 'tok':
            stack[-1].stmt = True
        elif r == 'dstart':
            decl_open = True
        elif r == 'dend':
            decl_open = False

    # header row: header tokens joined by single spaces, then the rest of the `[` line
    open_line = line_of[h]
    line = ' '.join(t.value for t in items[:h + 1])
    process(h)
    j = h + 1
    while j < n and line_of[j] == open_line:
        line += _sep(src, items, j, mirror, spaced, neg) + text_of(items[j])
        process(j)
        j += 1
    rows.append(line)
    last_row_first = h if j >= n else None

    for ln in range(open_line + 1, line_of[-1] + 1):
        if ln in raw:
            end = starts[ln + 1] - 1 if ln + 1 < len(starts) else len(src)
            rows.append(src[starts[ln]:end])
            eff = 10 ** 6  # unknown: frames opened here indent like a fresh line
            while j < n and line_of[j] == ln:
                process(j)
                j += 1
            last_row_first = None
            continue
        if j >= n or line_of[j] != ln:
            rows.append(None)
            continue
        first = j
        f = stack[-1]
        if role[j] == 'close':
            indent = f.indent
        elif f.kind in ('lit', 'paren'):
            indent = f.indent + 1
        else:
            indent = f.indent + 1 + (1 if (f.stmt or decl_open) else 0)
        line = '\t' * indent + text_of(items[j])
        eff = indent
        process(j)
        j += 1
        while j < n and line_of[j] == ln:
            line += _sep(src, items, j, mirror, spaced, neg) + text_of(items[j])
            process(j)
            j += 1
        rows.append(line)
        last_row_first = first

    # blank lines: at most one after the method's '[' (Squeak's method template has one,
    # so keep whatever the author chose), none before its ']', runs collapse
    head, body = rows[0], rows[1:]
    if last_row_first == n - 1:
        while len(body) >= 2 and body[-2] is None:
            body.pop(-2)
    out = [head]
    for r in body:
        if r is None and out[-1] is None:
            continue
        out.append(r)
    return '\n'.join('' if r is None else r for r in out)


# --------------------------------------------------------------------------- files


def _chunks(text: str):
    """Parse `text`; returns (chunks, ok, parsed). chunk = [start, end, kind, extra, bad]."""
    f = parse_tonel(text)
    d = f.definition
    if d is None:
        return [], False, f
    chunks = []
    p = 0
    while p < len(text) and text[p].isspace():
        p += 1
    cstart = None
    if d.comment is not None and text.startswith('"', p) and p < d.span[0]:
        cstart = p
    chunks.append([cstart if cstart is not None else d.span[0], d.span[1], 'def', cstart, False])
    for m in f.methods:
        chunks.append([m.start, m.body_end, 'method', m, False])
    for x in f.diags:
        if x.severity != ERROR:
            continue
        for c in chunks:
            if c[0] <= x.start < c[1] or (x.start == c[1] and x.start > c[0]):
                c[4] = True
                break
        else:
            return chunks, False, f
    for a, b in zip(chunks, chunks[1:]):
        if b[0] < a[1]:
            return chunks, False, f
    return chunks, True, f


def _format_chunk(text: str, c) -> str:
    start, end, kind, extra = c[0], c[1], c[2], c[3]
    src = text[start:end]
    if kind == 'def':
        if extra is None:
            new = format_definition(src)
        else:
            # class comment: verbatim, the definition on the next line
            q = extra + 1
            while True:
                q = text.find('"', q)
                if q < 0 or not text.startswith('"', q + 1):
                    break
                q += 2
            if q < 0 or q >= end:
                raise Unformattable('class comment')
            dstart = _WS0.match(text, q + 1).end()
            gap = text[q + 1:dstart]
            new = text[extra:q + 1] + ('\n' if gap.strip() == '' else gap) + \
                format_definition(text[dstart:end])
        if not same_tokens(src, new, ston=True):
            raise Unformattable('token mismatch')
        return new
    m = extra
    hs = m.header_start
    meta = ''
    if m.start < hs:
        me = _metadata_end(text, m.start, hs)
        if text[me:hs].strip():
            raise Unformattable('text between metadata and header')
        msrc = text[m.start:me]
        meta = format_metadata(msrc)
        if not same_tokens(msrc, meta, ston=True):
            raise Unformattable('token mismatch (metadata)')
        meta += '\n'
    body = text[hs:end]
    items, diags = lex(body, ston=False)
    if diags:
        raise Unformattable('lexer errors')
    new_body = format_method(body, items)
    if [(t.kind, t.value) for t in items] + [('diags', 0)] != signature(new_body, ston=False):
        raise Unformattable('token mismatch (method)')
    return meta + new_body


_WS = re.compile(r'\s+')
_cache: dict[tuple[str, str], str] = {}  # (chunk kind, chunk text) -> formatted chunk
_WS0 = re.compile(r'\s*')


def _lexer_ok() -> bool:
    """_CLexer relies on tonel.Lexer calling _skip(); make sure comments are still seen."""
    toks, _ = lex('x "c" y', ston=False)
    return [t.kind for t in toks] == ['ident', 'comment', 'ident']


def _format(text: str, rng: tuple[int, int] | None) -> str:
    if '\r' in text or not _lexer_ok():  # CRLF files: leave them alone
        return text
    chunks, ok, before = _chunks(text)
    if not ok or not chunks:
        return text
    full = rng is None
    out: list[str] = []
    prev = 0
    for i, c in enumerate(chunks):
        gap = text[prev:c[0]]
        if full and not gap.strip():
            gap = '' if i == 0 else '\n\n'
        out.append(gap)
        src = text[c[0]:c[1]]
        if not c[4] and (full or (c[0] < rng[1] and c[1] > rng[0]) or
                         (rng[0] == rng[1] and c[0] <= rng[0] <= c[1])):
            key = (c[2], src)
            hit = _cache.get(key)
            if hit is None:
                try:
                    hit = _format_chunk(text, c)
                except Exception:  # Unformattable, or a bug: never break a save
                    hit = src
                if len(_cache) > 20000:
                    _cache.clear()
                _cache[key] = hit
                _cache[(c[2], hit)] = hit  # idempotent: the result formats to itself
            src = hit
        out.append(src)
        prev = c[1]
    tail = text[prev:]
    out.append('\n' if full and not tail.strip() else tail)
    new = ''.join(out)
    if new == text:
        return text
    # final safety net for the whole file
    if _WS.sub('', new) != _WS.sub('', text):
        return text
    after = parse_tonel(new)
    if [m.selector for m in before.methods] != [m.selector for m in after.methods] or \
            sum(d.severity == ERROR for d in after.diags) > sum(d.severity == ERROR for d in before.diags):
        return text
    return new


def format_text(text: str) -> str:
    return _format(text, None)


def format_range(text: str, start: int, end: int) -> str:
    """Formats the chunks (definition, methods) overlapping [start, end)."""
    return _format(text, (start, end))


# --------------------------------------------------------------------------- CLI


def _st_files(paths: list[str]) -> list[str]:
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
                out.extend(os.path.join(root, f) for f in sorted(files) if f.endswith('.st'))
        else:
            out.append(p)
    return out


def cli(args: list[str]) -> int:
    """server.py --format [--diff|--write] PATH...  (default --diff; exit 1 if anything would change)"""
    write = '--write' in args
    paths = [a for a in args if a not in ('--diff', '--write')] or ['.']
    changed = errors = 0
    for path in _st_files(paths):
        try:
            with open(path, encoding='utf-8', newline='') as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as e:
            print(f'{path}: {e}', file=sys.stderr)
            errors += 1
            continue
        new = format_text(text)
        if new == text:
            continue
        changed += 1
        if write:
            with open(path, 'w', encoding='utf-8', newline='') as fh:
                fh.write(new)
            print(f'formatted {path}')
        else:
            sys.stdout.writelines(difflib.unified_diff(
                text.splitlines(keepends=True), new.splitlines(keepends=True),
                f'a/{path}', f'b/{path}'))
    if not write and changed:
        print(f'{changed} file(s) would be reformatted', file=sys.stderr)
    return 2 if errors else 1 if changed and not write else 0


if __name__ == '__main__':
    sys.exit(cli(sys.argv[1:]))
