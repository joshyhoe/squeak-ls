"""Extra LSP features for smalltalk-ls, mixed into server.Server.

semantic tokens, folding ranges, signature help, implementation, type and call
hierarchy, code lens, selection ranges and fuzzy workspace symbols.

Everything here works on character offsets and the Workspace index
(`self.ws`); positions are converted with `self.lines(path)` only at the end.
"""
from __future__ import annotations

import os
from urllib.parse import quote, unquote, urlparse

from tonel import Assign, Block, Brace, Cascade, CascadeRef, Lexer, MethodDef, Return, Send

# ----------------------------------------------------------------------------- semantic tokens
# Types are chosen so Neovim's default `@lsp.type.*` links give sensible colors:
#   class -> @type, property -> @property, parameter -> @variable.parameter,
#   variable -> @variable, method -> @function.method, operator -> @operator,
#   keyword -> @keyword, enumMember -> @constant, decorator -> @attribute.
# `unresolvedReference` (undeclared variables) has no default link; tokyonight
# undercurls it (the diagnostic marks it anyway).
TOKEN_TYPES = ['class', 'property', 'parameter', 'variable', 'method', 'operator', 'keyword',
               'enumMember', 'decorator', 'unresolvedReference']
TOKEN_MODIFIERS = ['declaration', 'readonly', 'static', 'defaultLibrary']
_T = {n: i for i, n in enumerate(TOKEN_TYPES)}
_DECL, _RO, _STATIC, _LIB = 1, 2, 4, 8

SYM_CLASS, SYM_METHOD = 5, 6


def _uri(path: str) -> str:
    return 'file://' + quote(path)


def _path(uri: str) -> str:
    return os.path.normpath(unquote(urlparse(uri).path))


def _u16(s: str) -> int:
    return len(s) + sum(1 for c in s if ord(c) > 0xFFFF)


# ----------------------------------------------------------------------------- fuzzy matching


def _boundaries(name: str) -> set[int]:
    out = {0}
    for i in range(1, len(name)):
        c, p = name[i], name[i - 1]
        if (c.isupper() and not p.isupper()) or (c.isalnum() and not p.isalnum()) or \
                (c.isdigit() and not p.isdigit()):
            out.add(i)
    return out


def _subseq(q: str, s: str, start: int = 0) -> bool:
    it = iter(s[start:])
    return all(c in it for c in q)


def fuzzy_score(query: str, name: str) -> float | None:
    """Score `name` against `query` (higher is better), None if it doesn't match.

    Case-insensitive subsequence match that prefers word starts, so `gRM`,
    `getres` and `grm` all find `getParentResourceManager`.
    """
    if not query:
        return 0.0
    q, nl = query.lower(), name.lower()
    i = nl.find(q)
    if i >= 0:
        score = 100.0 + 3 * len(q)
        if i == 0:
            score += 40
        elif i in _boundaries(name):
            score += 20
        if name.startswith(query):
            score += 5
        return score - 0.2 * len(name) - 0.5 * i
    if not _subseq(q, nl):
        return None
    bounds = _boundaries(name)
    # greedy, preferring the next word start that still allows a full match
    pos, score, prev = 0, 0.0, -2
    for k, c in enumerate(q):
        rest = q[k + 1:]
        pick = -1
        j = pos
        while True:
            j = nl.find(c, j)
            if j < 0:
                break
            if j in bounds and _subseq(rest, nl, j + 1):
                pick = j
                break
            j += 1
        if pick < 0:
            pick = nl.find(c, pos)
        if pick in bounds:
            score += 10
        if pick == prev + 1:
            score += 5
        if pick == 0:
            score += 15
        if query[k] == name[pick]:
            score += 1
        prev = pick
        pos = pick + 1
    return score - 0.2 * len(name)


# ----------------------------------------------------------------------------- source scanning


def _comment_spans(text: str, start: int, end: int):
    """Yield (start, end) of the "comments" in Smalltalk code between start and end."""
    i = start
    while i < end:
        c = text[i]
        if c == '"':
            j = text.find('"', i + 1)
            if j < 0 or j >= end:
                return
            yield i, j + 1
            i = j + 1
        elif c == "'":
            j = i + 1
            while j < end:
                if text[j] == "'":
                    if j + 1 < end and text[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            i = j + 1
        elif c == '$':
            i += 2
        else:
            i += 1


def _children(node):
    if isinstance(node, Send):
        if not isinstance(node.receiver, CascadeRef):
            yield node.receiver
        yield from node.args
    elif isinstance(node, Assign):
        yield node.target
        yield node.value
    elif isinstance(node, Cascade):
        yield node.receiver
        yield from node.sends
    elif isinstance(node, Block):
        yield from node.body
    elif isinstance(node, Return):
        yield node.value
    elif isinstance(node, Brace):
        yield from node.items


def _walk(nodes):
    for n in nodes:
        yield n
        yield from _walk(_children(n))


class FeaturesMixin:
    def extra_capabilities(self) -> dict:
        nxt = getattr(super(), 'extra_capabilities', None)
        caps = dict(nxt()) if nxt else {}
        caps.update({
            'semanticTokensProvider': {
                'legend': {'tokenTypes': TOKEN_TYPES, 'tokenModifiers': TOKEN_MODIFIERS},
                'full': True,
                'range': True,
            },
            'foldingRangeProvider': True,
            'signatureHelpProvider': {'triggerCharacters': [':', ' ']},
            'implementationProvider': True,
            'typeHierarchyProvider': True,
            'callHierarchyProvider': True,
            'codeLensProvider': {'resolveProvider': False},
            'selectionRangeProvider': True,
            'workspaceSymbolProvider': True,
        })
        return caps

    # ------------------------------------------------------------------ shared helpers
    def _path_of(self, params: dict) -> str | None:
        path = _path(params['textDocument']['uri'])
        return path if self.ws is not None and path in self.ws.files else None

    def _method_at(self, path: str, off: int, body_only: bool = False) -> MethodDef | None:
        for m in self.ws.files[path].tonel.methods:
            if body_only:
                if m.body_open < off < m.body_end:
                    return m
            elif m.start <= off < m.body_end:
                return m
        return None

    def _line(self, path: str, off: int) -> int:
        return self.lines(path).pos(off)['line']

    # ------------------------------------------------------------------ semantic tokens
    def semantic_tokens(self, path: str) -> list[tuple[int, int, int, int]]:
        """Sorted, non-overlapping, single-line (start, end, type index, modifier bits)."""
        ws = self.ws
        sf = ws.files[path]
        a = ws.analysis(path)
        cache = self.__dict__.setdefault('_st_cache', {})
        hit = cache.get(path)
        if hit is not None and hit[0] is a and hit[1] is sf.text and hit[2] == ws.gen:
            return hit[3]
        text = sf.text
        out: list[tuple[int, int, int, int]] = []
        add = out.append
        infos: dict[str, object] = {}

        def info(name):
            if name not in infos:
                infos[name] = ws.class_info(name)
            return infos[name]

        for o in a.occs:
            k = o.kind
            mods = _DECL if o.decl else 0
            if k == 'class':
                if o.name not in ws.ws_classes:
                    mods |= _LIB
                add((o.start, o.end, _T['class'], mods))
            elif k == 'local':
                if o.binding is not None and o.binding.kind in ('arg', 'blockarg'):
                    add((o.start, o.end, _T['parameter'], mods | _RO))
                else:
                    add((o.start, o.end, _T['variable'], mods))
            elif k == 'field':
                ci = info(o.owner) if o.owner else None
                if o.side == 'class' or (ci is not None and o.name in ci.cvars):
                    mods |= _STATIC
                add((o.start, o.end, _T['property'], mods))
            elif k == 'pseudo':
                if o.name in ('true', 'false', 'nil'):
                    add((o.start, o.end, _T['enumMember'], _RO | _LIB))
                else:
                    add((o.start, o.end, _T['keyword'], 0))
            elif k == 'selector':
                if o.side == 'class' and (o.decl or o.recv):
                    mods |= _STATIC
                if o.decl:
                    add((o.start, o.end, _T['method'], mods))
                else:
                    if o.name not in ws.implementors:
                        mods |= _LIB
                    binary = not (o.name[:1].isalpha() or o.name[:1] == '_')
                    add((o.start, o.end, _T['operator' if binary else 'method'], mods))
            elif k == 'symbol':
                add((o.start, o.end, _T['enumMember'], 0))
            elif k == 'global':
                add((o.start, o.end, _T['variable'], _STATIC | _LIB))
            elif k == 'undeclared':
                add((o.start, o.end, _T['unresolvedReference'], 0))

        d = sf.tonel.definition
        if d is not None:
            s = d.span[0]
            add((s, s + len(d.kind), _T['keyword'], 0))
            for e in d.entries.values():
                add((e.key_start, e.key_end, _T['decorator'], 0))
        for m in sf.tonel.methods:
            self._st_method_extras(text, m, add)

        out.sort(key=lambda t: (t[0], -t[1]))
        clean = []
        last = -1
        for t in out:
            if t[0] >= last and t[1] > t[0] and '\n' not in text[t[0]:t[1]]:
                clean.append(t)
                last = t[1]
        cache[path] = (a, sf.text, ws.gen, clean)
        return clean

    @staticmethod
    def _st_method_extras(text: str, m: MethodDef, add) -> None:
        # metadata keys: `{ #category : 'accessing' }`
        if m.start < m.header_start:
            lx = Lexer(text, m.start, [], ston=True)
            prev = None
            while True:
                t = lx.next()
                if t.kind == 'eof' or t.start >= m.header_start:
                    break
                if t.kind == ':' and prev is not None and prev.kind == 'symbol':
                    add((prev.start, prev.end, _T['decorator'], 0))
                prev = t
        # `Foo class >> bar`
        if m.class_side:
            j = text.find('class', m.class_name_span[1], m.body_open)
            if j >= 0:
                add((j, j + 5, _T['keyword'], 0))
        # pragmas `<primitive: 60>` before/after the temporaries
        if m.body is None:
            return
        lx = Lexer(text, m.body_open + 1, [])
        t = lx.next()
        for _ in range(3):
            if t.kind == 'binary' and t.value == '<' and lx.peek().kind in ('keyword', 'ident'):
                first = True
                while True:
                    t = lx.next()
                    if t.kind in ('eof', ']') or (t.kind == 'binary' and t.value.startswith('>')):
                        break
                    if t.kind == 'keyword' or (first and t.kind == 'ident'):
                        add((t.start, t.end, _T['decorator'], 0))
                    first = False
                t = lx.next()
            elif t.kind == 'binary' and t.value == '|':
                while True:
                    t = lx.next()
                    if t.kind in ('eof', ']') or (t.kind == 'binary' and t.value == '|'):
                        break
                t = lx.next()
            else:
                break

    def _encode_tokens(self, path: str, toks) -> list[int]:
        li = self.lines(path)
        text = self.ws.files[path].text
        data: list[int] = []
        pl = pc = 0
        for s, e, typ, mods in toks:
            p = li.pos(s)
            line, ch = p['line'], p['character']
            length = _u16(text[s:e]) if self.utf16 else e - s
            data += [line - pl, ch - pc if line == pl else ch, length, typ, mods]
            pl, pc = line, ch
        return data

    def on_textDocument_semanticTokens_full(self, params: dict):
        path = self._path_of(params)
        if path is None:
            return {'data': []}
        return {'data': self._encode_tokens(path, self.semantic_tokens(path))}

    def on_textDocument_semanticTokens_range(self, params: dict):
        path = self._path_of(params)
        if path is None:
            return {'data': []}
        li = self.lines(path)
        s = li.offset(params['range']['start'])
        e = li.offset(params['range']['end'])
        toks = [t for t in self.semantic_tokens(path) if t[1] > s and t[0] < e]
        return {'data': self._encode_tokens(path, toks)}

    # ------------------------------------------------------------------ folding
    def on_textDocument_foldingRange(self, params: dict):
        path = self._path_of(params)
        if path is None:
            return []
        sf = self.ws.files[path]
        text = sf.text
        out: list[dict] = []
        seen = set()

        def add(s: int, e: int, kind: str | None = None, collapsed: str | None = None):
            if e <= s:
                return
            sl, el = self._line(path, s), self._line(path, e - 1)
            if el <= sl or (sl, el) in seen:
                return
            seen.add((sl, el))
            r = {'startLine': sl, 'endLine': el}
            if kind:
                r['kind'] = kind
            if collapsed:
                r['collapsedText'] = collapsed
            out.append(r)

        # class comment before the definition (Tonel doubles quotes inside it)
        p = len(text) - len(text.lstrip())
        if text.startswith('"', p):
            q = p + 1
            while True:
                q = text.find('"', q)
                if q < 0 or not text.startswith('"', q + 1):
                    break
                q += 2
            if q > 0:
                add(p, q + 1, 'comment')
        d = sf.tonel.definition
        if d is not None:
            add(d.span[0], d.span[1], None, f'{d.kind} {d.name}')
        for m in sf.tonel.methods:
            # metadata `{ ... }` and the method are separate folds, so a closed
            # method shows its header line rather than a lone `{`
            if m.start < m.header_start:
                add(m.start, text.rfind('}', m.start, m.header_start) + 1, None, '{ … }')
            header = ' '.join(text[m.header_start:m.body_open].split())
            add(m.header_start, m.body_end, None, header + ' [ … ]')
            for cs, ce in _comment_spans(text, m.body_open + 1, m.body_end):
                add(cs, ce, 'comment')
            if m.body is not None:
                for n in _walk(m.body.statements):
                    if isinstance(n, (Block, Brace)):
                        add(n.start, n.end)
        out.sort(key=lambda r: (r['startLine'], -r['endLine']))
        return out

    # ------------------------------------------------------------------ signature help
    def on_textDocument_signatureHelp(self, params: dict):
        at = self.doc_at(params)
        if at is None:
            return None
        path, off = at
        text = self.ws.files[path].text
        m = self._method_at(path, off, body_only=True)
        if m is None:
            return None
        lx = Lexer(text, m.body_open + 1, [])
        toks = []
        while True:
            t = lx.next()
            if t.kind == 'eof' or t.start >= off:
                break
            toks.append(t)
        # walk back to the start of the innermost unfinished keyword message
        depth = 0
        kws: list[str] = []
        first = -1
        i = len(toks) - 1
        while i >= 0:
            t = toks[i]
            k = t.kind
            if k in (')', ']', '}'):
                depth += 1
            elif k in ('(', '[', '{', 'litarray', 'bytearray'):
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0:
                if k in ('.', '^', 'assign', ';', ':'):
                    break
                if k == 'keyword':
                    kws.insert(0, t.value)
                    first = i
            i -= 1
        if not kws:
            return None
        typed = ''.join(kws)
        rtype = None
        r = first - 1
        if r >= 0 and (r == i + 1 or (r >= 1 and toks[r - 1].kind == 'binary' and toks[r - 1].value == '|')):
            rtype = self._receiver_type(path, m, toks[r], off)
        cands = self._signature_candidates(typed, rtype)
        if not cands and rtype is not None:
            rtype = None
            cands = self._signature_candidates(typed, None)
        if not cands:
            return None
        active = len(kws) - 1
        sigs = [self._signature(sel, owner, rtype, active) for sel, owner in cands[:12]]
        return {'signatures': sigs, 'activeSignature': 0, 'activeParameter': active}

    def _receiver_type(self, path: str, m: MethodDef, tok, off: int):
        ws = self.ws
        side = 'class' if m.class_side else 'instance'
        if tok.kind == 'string':
            return ('ByteString', 'instance') if ws.class_info('ByteString') else None
        if tok.kind == 'symbol':
            return ('ByteSymbol', 'instance') if ws.class_info('ByteSymbol') else None
        if tok.kind != 'ident':
            return None
        n = tok.value
        if n == 'self':
            return (m.class_name, side)
        if n == 'super':
            ci = ws.class_info(m.class_name)
            return (ci.superclass, side) if ci and ci.superclass else None
        if n[:1].isupper() and ws.class_info(n) is not None:
            if any(n in s.bindings for s in ws.analysis(path).scopes_at(off)):
                return None
            if n in ws.fields(m.class_name, side)[0]:
                return None
            return (n, 'class')
        return None

    def _signature_candidates(self, typed: str, rtype) -> list[tuple[str, str]]:
        ws = self.ws
        if rtype is not None:
            pool = ws.chain_selectors(*rtype)
        else:
            pool = {s: 'workspace' for s in ws.implementors if s.startswith(typed)}
            for s in ws.image.selectors:
                if s.startswith(typed):
                    pool.setdefault(s, 'image')
        cands = [(s, o) for s, o in pool.items() if s.startswith(typed) and s[:1].isalpha()]
        cands.sort(key=lambda c: (c[0].count(':'), c[0] not in ws.implementors, c[0]))
        return cands

    def _signature(self, sel: str, owner: str, rtype, active: int) -> dict:
        ws = self.ws
        found = ws.lookup_method(rtype[0], rtype[1], sel) if rtype is not None else None
        if found is None:
            impls = ws.implementors.get(sel)
            found = impls[0] if impls else None
        kws = [k + ':' for k in sel.split(':')[:-1]]
        args = [a.name for a in found[0].args] if found else []
        label = ''
        params = []
        for i, k in enumerate(kws):
            if i:
                label += ' '
            s = _u16(label)
            label += f'{k} {args[i] if i < len(args) else f"arg{i + 1}"}'
            params.append({'label': [s, _u16(label)]})
        if owner in ('workspace', 'image'):
            labels = sorted({mm.side_label for mm, _ in ws.implementors.get(sel, [])})
            where = ', '.join(f'`{x}`' for x in labels[:6]) + (' …' if len(labels) > 6 else '')
            where = where or 'image'
        else:
            where = f'`{owner}`'
        doc = f'`#{sel}` · {where}'
        if found:
            snippet = self.method_snippet(found[0])
            if '\n' in snippet:
                doc += '\n\n' + snippet.split('\n', 1)[1].strip()
        return {'label': label, 'parameters': params, 'activeParameter': min(active, len(kws) - 1),
                'documentation': {'kind': 'markdown', 'value': doc}}

    # ------------------------------------------------------------------ implementation
    def on_textDocument_implementation(self, params: dict):
        """Selector: every workspace implementor. Class: its workspace subclasses."""
        hit = self.occ_at(params)
        if hit is None:
            return None
        path, a, o = hit
        ws = self.ws
        if o.kind in ('selector', 'symbol'):
            return [self.method_loc(m, p) for m, p in ws.implementors.get(o.name, [])] or None
        if o.kind == 'class':
            out = []
            for name in sorted(self._subclasses(o.name)):
                h = ws.ws_classes.get(name)
                if h:
                    out.append(self.loc(h[1], *h[0].name_span))
            return out or None
        return None

    # ------------------------------------------------------------------ type hierarchy
    # Image classes have no source location. Their items point at the place in
    # the workspace where the walk met them (e.g. the `#superclass : #Morph` of a
    # workspace class, or the reference the hierarchy was opened on); their
    # `detail` starts with "image". Image-only subclasses are not listed.
    def _type_item(self, name: str, ref: dict | None) -> dict | None:
        ws = self.ws
        h = ws.ws_classes.get(name)
        if h is not None:
            d, p = h
            return {'name': name, 'kind': SYM_CLASS, 'detail': d.category or '',
                    'uri': _uri(p), 'range': self.lines(p).range(*d.span),
                    'selectionRange': self.lines(p).range(*d.name_span),
                    'data': {'name': name, 'ref': ref}}
        ci = ws.class_info(name)
        if ci is None or ref is None:
            return None
        return {'name': name, 'kind': SYM_CLASS, 'detail': f'image · {ci.category}',
                'uri': ref['uri'], 'range': ref['range'], 'selectionRange': ref['range'],
                'data': {'name': name, 'ref': ref}}

    def on_textDocument_prepareTypeHierarchy(self, params: dict):
        at = self.doc_at(params)
        if at is None:
            return None
        path, off = at
        ws = self.ws
        o = ws.analysis(path).occ_at(off)
        name, ref = None, None
        if o is not None and o.kind == 'class':
            name, ref = o.name, self.loc(path, o.start, o.end)
        elif o is not None and o.kind == 'pseudo' and o.name in ('self', 'super'):
            m = self._method_at(path, off)
            if m is not None:
                name, ref = m.class_name, self.loc(path, o.start, o.end)
                if o.name == 'super':
                    ci = ws.class_info(name)
                    name = ci.superclass if ci else None
        else:  # anywhere else: the class of the method / file
            m = self._method_at(path, off)
            d = ws.files[path].tonel.definition
            if m is not None:
                name, ref = m.class_name, self.loc(path, *m.class_name_span)
            elif d is not None and d.kind in ('Class', 'Trait', 'Extension') and d.name:
                name, ref = d.name, self.loc(path, *d.name_span)
        if not name:
            return None
        item = self._type_item(name, ref)
        return [item] if item else None

    def on_typeHierarchy_supertypes(self, params: dict):
        data = (params.get('item') or {}).get('data') or {}
        name = data.get('name')
        ws = self.ws
        ci = ws.class_info(name) if name else None
        if ci is None or not ci.superclass:
            return []
        ref = data.get('ref')
        h = ws.ws_classes.get(name)
        if h is not None and h[0].superclass_span:
            ref = self.loc(h[1], *h[0].superclass_span)
        item = self._type_item(ci.superclass, ref)
        return [item] if item else []

    def on_typeHierarchy_subtypes(self, params: dict):
        data = (params.get('item') or {}).get('data') or {}
        out = []
        for sub in sorted(self.ws.subclasses.get(data.get('name'), [])):
            item = self._type_item(sub, None)
            if item:
                out.append(item)
        return out

    # ------------------------------------------------------------------ call hierarchy
    def _call_item(self, m: MethodDef, path: str) -> dict:
        li = self.lines(path)
        return {'name': f'{m.side_label} >> {m.selector}', 'kind': SYM_METHOD,
                'detail': m.category or '', 'uri': _uri(path),
                'range': li.range(m.header_start, m.body_end),
                'selectionRange': li.range(m.selector_parts[0][0], m.selector_parts[-1][1]),
                'data': {'path': path, 'cls': m.class_name,
                         'side': 'class' if m.class_side else 'instance', 'sel': m.selector}}

    def _image_call_item(self, sel: str, path: str, s: int, e: int) -> dict:
        """A selector without workspace implementors; located at the send itself."""
        r = self.lines(path).range(s, e)
        return {'name': f'#{sel}', 'kind': SYM_METHOD, 'detail': 'image (no workspace implementor)',
                'uri': _uri(path), 'range': r, 'selectionRange': r,
                'data': {'path': path, 'sel': sel, 'image': True}}

    def _targets(self, o) -> list:
        """Workspace implementors a send/symbol occurrence may reach (receiver-aware)."""
        ws = self.ws
        impls = ws.implementors.get(o.name, [])
        if o.kind == 'selector' and o.recv:
            cls, side, how = o.recv
            found = ws.lookup_method(cls, side, o.name)
            picks = [found] if found else []
            if how == 'self':
                sub = self._subclasses(cls)
                picks += [(m, p) for m, p in impls
                          if m.class_name in sub and m.class_side == (side == 'class')]
            return picks
        return list(impls)

    def _item_method(self, data: dict):
        if data.get('image') or 'cls' not in data:
            return None
        lst = self.ws.methods.get((data['cls'], data['side']), {}).get(data['sel']) or []
        for m, p in lst:
            if p == data.get('path'):
                return m, p
        return lst[0] if lst else None

    def on_textDocument_prepareCallHierarchy(self, params: dict):
        at = self.doc_at(params)
        if at is None:
            return None
        path, off = at
        o = self.ws.analysis(path).occ_at(off)
        if o is not None and o.kind == 'selector' and o.decl and o.method is not None:
            return [self._call_item(o.method, path)]
        if o is not None and o.kind in ('selector', 'symbol'):
            targets = self._targets(o)
            if targets:
                return [self._call_item(m, p) for m, p in targets]
            return [self._image_call_item(o.name, path, o.start, o.end)]
        m = self._method_at(path, off)  # anywhere else in a method: that method
        return [self._call_item(m, path)] if m is not None else None

    def _may_call(self, o, data: dict, target) -> bool:
        """Can the send `o` reach the method `target` (receiver-aware)?"""
        if o.kind != 'selector' or not o.recv or target is None:
            return True
        ws = self.ws
        cls, side, how = o.recv
        if side != data['side']:
            return False
        found = ws.lookup_method(cls, side, o.name)
        if found is not None and found[0] is target[0]:
            return True
        if how == 'self' and data['cls'] in self._subclasses(cls):
            return True
        if found is None:
            return not ws.chain(cls)[1]  # unknown superclass: can't tell
        return False

    def on_callHierarchy_incomingCalls(self, params: dict):
        data = (params.get('item') or {}).get('data') or {}
        sel = data.get('sel')
        if not sel:
            return []
        ws = self.ws
        target = self._item_method(data)
        groups: dict[int, tuple[dict, list]] = {}
        for p in list(ws.files):
            methods = ws.files[p].tonel.methods
            for o in ws.analysis(p).occs:
                if o.decl or o.name != sel or o.kind not in ('selector', 'symbol'):
                    continue
                if not self._may_call(o, data, target):
                    continue
                m = next((m for m in methods if m.body_open < o.start < m.body_end), None)
                if m is None:
                    continue
                g = groups.get(id(m))
                if g is None:
                    g = groups[id(m)] = (self._call_item(m, p), [])
                g[1].append(self.lines(p).range(o.start, o.end))
        return [{'from': item, 'fromRanges': rs} for item, rs in groups.values()]

    def on_callHierarchy_outgoingCalls(self, params: dict):
        data = (params.get('item') or {}).get('data') or {}
        hit = self._item_method(data)
        if hit is None:
            return []
        m, path = hit
        li = self.lines(path)
        groups: dict[int, tuple[dict, list]] = {}
        image: dict[str, tuple[dict, list]] = {}
        for o in self.ws.analysis(path).occs:
            if o.decl or not (m.body_open < o.start < m.body_end) or o.kind not in ('selector', 'symbol'):
                continue
            targets = self._targets(o)
            r = li.range(o.start, o.end)
            if not targets:
                if o.kind == 'symbol':
                    continue
                g = image.get(o.name)
                if g is None:
                    g = image[o.name] = (self._image_call_item(o.name, path, o.start, o.end), [])
                g[1].append(r)
                continue
            for tm, tp in targets:
                g = groups.get(id(tm))
                if g is None:
                    g = groups[id(tm)] = (self._call_item(tm, tp), [])
                g[1].append(r)
        return [{'to': item, 'fromRanges': rs} for item, rs in list(groups.values()) + list(image.values())]

    # ------------------------------------------------------------------ code lens
    def _sender_counts(self) -> dict[str, int]:
        ws = self.ws
        analyses = [ws.analysis(p) for p in ws.files]
        cached = self.__dict__.get('_lens_cache')
        if cached is not None and len(cached[0]) == len(analyses) and \
                all(x is y for x, y in zip(cached[0], analyses)):
            return cached[1]
        counts: dict[str, int] = {}
        for a in analyses:
            for o in a.occs:
                if not o.decl and o.kind in ('selector', 'symbol'):
                    counts[o.name] = counts.get(o.name, 0) + 1
        self._lens_cache = (analyses, counts)
        return counts

    def on_textDocument_codeLens(self, params: dict):
        """`N senders · M implementors` above each method (display only)."""
        path = self._path_of(params)
        if path is None:
            return []
        counts = self._sender_counts()
        ws = self.ws
        li = self.lines(path)
        out = []
        for m in ws.files[path].tonel.methods:
            n = counts.get(m.selector, 0)
            k = len(ws.implementors.get(m.selector, []))
            title = f'{n} sender{"s" if n != 1 else ""} · {k} implementor{"s" if k != 1 else ""}'
            out.append({'range': li.range(m.selector_parts[0][0], m.selector_parts[-1][1]),
                        'command': {'title': title, 'command': ''}})
        return out

    # ------------------------------------------------------------------ selection range
    def on_textDocument_selectionRange(self, params: dict):
        path = self._path_of(params)
        if path is None:
            return None
        li = self.lines(path)
        out = []
        for pos in params.get('positions') or []:
            off = li.offset(pos)
            node = None
            for s, e in reversed(self._selection_spans(path, off)):
                node = {'range': li.range(s, e), **({'parent': node} if node else {})}
            out.append(node or {'range': li.range(off, off)})
        return out

    def _selection_spans(self, path: str, off: int) -> list[tuple[int, int]]:
        """Nested spans containing `off`, innermost first:
        token, expression (with and without parentheses), statement, method body,
        method, method with metadata, file."""
        ws = self.ws
        sf = ws.files[path]
        text = sf.text
        cand: list[tuple[int, int]] = []
        o = ws.analysis(path).occ_at(off)
        if o is not None:
            cand.append((o.start, o.end))
        m = self._method_at(path, off)
        if m is not None:
            if m.body is not None and m.body_open < off < m.body_end:
                outer = self._outer_spans(text, m)
                chain = set()
                for n in _walk(m.body.statements):
                    os_, oe = outer.get(id(n), (n.start, n.end))
                    if os_ <= off <= oe:
                        chain.add((n.start, n.end))
                        chain.add((os_, oe))
                cand += sorted(chain, key=lambda se: se[1] - se[0])
                s, e = m.body_open + 1, m.body_end - 1
                while s < e and text[s].isspace():
                    s += 1
                while e > s and text[e - 1].isspace():
                    e -= 1
                cand.append((s, e))
            cand.append((m.header_start, m.body_end))
            cand.append((m.start, m.body_end))
        else:
            d = sf.tonel.definition
            if d is not None and d.span[0] <= off <= d.span[1]:
                for en in d.entries.values():
                    if en.key_start <= off <= en.value.end:
                        cand.append((en.value.start, en.value.end))
                        cand.append((en.key_start, en.value.end))
                cand.append(d.span)
        cand.append((0, len(text)))
        out: list[tuple[int, int]] = []
        for s, e in cand:
            if not (s <= off <= e):
                continue
            if out:
                ps, pe = out[-1]
                if (s, e) == (ps, pe) or not (s <= ps and pe <= e):
                    continue
            out.append((s, e))
        return out

    @staticmethod
    def _outer_spans(text: str, m: MethodDef) -> dict[int, tuple[int, int]]:
        """id(node) -> span including the parentheses the parser dropped."""
        lx = Lexer(text, m.body_open + 1, [])
        toks = []
        while True:
            t = lx.next()
            if t.kind == 'eof' or t.start >= m.body_end - 1:
                break
            toks.append(t)
        parens: dict[tuple[int, int], tuple[int, int]] = {}
        stack = []
        for i, t in enumerate(toks):
            if t.kind in ('(', 'litarray'):
                stack.append(i)
            elif t.kind == ')' and stack:
                j = stack.pop()
                if toks[j].kind == '(' and i > j + 1:
                    parens[(toks[j + 1].start, toks[i - 1].end)] = (toks[j].start, t.end)
        memo: dict[int, tuple[int, int]] = {}

        def span(n) -> tuple[int, int]:
            got = memo.get(id(n))
            if got is not None:
                return got
            if isinstance(n, Send):
                s = n.start if isinstance(n.receiver, CascadeRef) else span(n.receiver)[0]
                e = span(n.args[-1])[1] if n.args else n.end
            elif isinstance(n, (Assign, Return)):
                s, e = n.start, span(n.value)[1]
            elif isinstance(n, Cascade):
                s, e = span(n.receiver)[0], span(n.sends[-1])[1]
            else:
                s, e = n.start, n.end
            while (s, e) in parens:
                s, e = parens[(s, e)]
            memo[id(n)] = (s, e)
            return s, e

        for n in _walk(m.body.statements):
            span(n)
        return memo

    # ------------------------------------------------------------------ workspace symbols
    def on_workspace_symbol(self, params: dict):
        """Fuzzy, camel-case aware: `gRM`, `getres` find getParentResourceManager;
        `Factory>>init` or `fac init` restrict methods to matching classes."""
        query = (params.get('query') or '').strip()
        cls_q, sel_q = None, query
        for sep in ('>>', ' '):
            if sep in query:
                cls_q, sel_q = (x.strip() for x in query.split(sep, 1))
                break
        scored = []
        for path, sf in self.ws.files.items():
            d = sf.tonel.definition
            if cls_q is None and d is not None and d.kind in ('Class', 'Trait') and d.name:
                sc = fuzzy_score(query, d.name)
                if sc is not None:
                    scored.append((sc + 5, d.name, {
                        'name': d.name, 'kind': SYM_CLASS, 'location': self.loc(path, *d.name_span),
                        'containerName': d.category or ''}))
            for m in sf.tonel.methods:
                if cls_q is not None:
                    a = fuzzy_score(cls_q, m.class_name)
                    b = fuzzy_score(sel_q, m.selector)
                    if a is None or b is None:
                        continue
                    sc = a + b
                else:
                    sc = fuzzy_score(sel_q, m.selector)
                    if sc is None:
                        continue
                label = f'{m.side_label} >> {m.selector}'
                scored.append((sc, label, {
                    'name': label, 'kind': SYM_METHOD, 'location': self.method_loc(m, path),
                    'containerName': m.category or m.class_name}))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [x[2] for x in scored[:300]]
