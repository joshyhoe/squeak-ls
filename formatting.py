"""LSP formatting handlers (textDocument/formatting, rangeFormatting) for smalltalk-ls.

Mixed into server.Server. The formatter itself lives in formatter.py.
"""
from __future__ import annotations

import difflib
import os
from urllib.parse import unquote, urlparse

from formatter import format_range, format_text


def text_edits(old: str, new: str) -> list[tuple[int, int, str]]:
    """Minimal (start, end, replacement) edits turning `old` into `new`: a line diff,
    each changed block trimmed to the characters that actually differ."""
    if old == new:
        return []
    a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
    offs = [0]
    for line in a:
        offs.append(offs[-1] + len(line))
    edits = []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == 'equal':
            continue
        s, e = offs[i1], offs[i2]
        old_seg, new_seg = old[s:e], ''.join(b[j1:j2])
        p = 0
        lim = min(len(old_seg), len(new_seg))
        while p < lim and old_seg[p] == new_seg[p]:
            p += 1
        q = 0
        while q < lim - p and old_seg[-1 - q] == new_seg[-1 - q]:
            q += 1
        edits.append((s + p, e - q, new_seg[p:len(new_seg) - q]))
    return edits


class FormattingMixin:
    def extra_capabilities(self) -> dict:
        nxt = getattr(super(), 'extra_capabilities', None)
        caps = dict(nxt()) if nxt else {}
        caps['documentFormattingProvider'] = True
        caps['documentRangeFormattingProvider'] = True
        return caps

    def _format_edits(self, params: dict, rng: dict | None):
        path = os.path.normpath(unquote(urlparse(params['textDocument']['uri']).path))
        if self.ws is None or path not in self.ws.files:
            return []
        text = self.ws.files[path].text
        li = self.lines(path)
        if rng is None:
            new = format_text(text)
        else:
            new = format_range(text, li.offset(rng['start']), li.offset(rng['end']))
        return [{'range': li.range(s, e), 'newText': t} for s, e, t in text_edits(text, new)]

    def on_textDocument_formatting(self, params: dict):
        return self._format_edits(params, None)

    def on_textDocument_rangeFormatting(self, params: dict):
        return self._format_edits(params, params['range'])
