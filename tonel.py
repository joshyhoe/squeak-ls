"""Parsing for Tonel files (the .st format Git-S / Iceberg write) and Smalltalk code.

Everything works on absolute character offsets into the file text; conversion to
LSP line/column happens in server.py. The parsers never raise: problems are
collected as Diag objects and parsing continues as far as it sensibly can.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

ERROR, WARNING, INFO, HINT = 1, 2, 3, 4

BINARY_CHARS = frozenset('~!@%&*-+=\\|/<>,?')
SINGLE = frozenset('()[]{}.;^')


@dataclass(slots=True)
class Diag:
    start: int
    end: int
    severity: int
    message: str
    code: str = ''
    data: dict | None = None
    unnecessary: bool = False


@dataclass(slots=True)
class Tok:
    kind: str  # ident keyword binary assign number string char symbol litarray bytearray
    #            ( ) [ ] { } . ; ^ : eof error
    value: str
    start: int
    end: int


class Lexer:
    """Smalltalk tokenizer. `ston=True` switches string escapes to STON's backslash style."""

    def __init__(self, text: str, pos: int, diags: list[Diag], ston: bool = False):
        self.text = text
        self.pos = pos
        self.diags = diags
        self.ston = ston
        self._peeked: Tok | None = None

    def peek(self) -> Tok:
        if self._peeked is None:
            self._peeked = self._scan()
        return self._peeked

    def next(self) -> Tok:
        tok = self.peek()
        self._peeked = None
        return tok

    def reset(self, pos: int) -> None:
        self.pos = pos
        self._peeked = None

    def _skip(self, p: int) -> int:
        t, n = self.text, len(self.text)
        while p < n:
            c = t[p]
            if c.isspace():
                p += 1
            elif c == '"':
                q = t.find('"', p + 1)
                if q < 0:
                    self.diags.append(Diag(p, n, ERROR, 'Unterminated comment', 'syntax'))
                    return n
                p = q + 1
            else:
                break
        return p

    def _scan(self) -> Tok:
        t, n = self.text, len(self.text)
        p = self._skip(self.pos)
        if p >= n:
            self.pos = n
            return Tok('eof', '', n, n)
        c = t[p]
        if c.isalpha() or c == '_':
            q = p + 1
            while q < n and (t[q].isalnum() or t[q] == '_'):
                q += 1
            kind = 'ident'
            if q < n and t[q] == ':' and not (q + 1 < n and t[q + 1] == '='):
                q += 1
                kind = 'keyword'
            return self._tok(kind, p, q)
        if '0' <= c <= '9':  # not str.isdigit(): that accepts '²', which _NUMBER doesn't
            m = _NUMBER.match(t, p)
            return self._tok('number', p, m.end())
        if c == "'":
            return self._string(p, 'string')
        if c == '$':
            if p + 1 >= n:
                self.diags.append(Diag(p, n, ERROR, 'Character literal without character', 'syntax'))
                return self._tok('char', p, n)
            return self._tok('char', p, p + 2)
        if c == '#':
            return self._hash(p)
        if c == ':':
            if p + 1 < n and t[p + 1] == '=':
                return self._tok('assign', p, p + 2)
            return self._tok(':', p, p + 1)
        if c in SINGLE:
            return self._tok(c, p, p + 1)
        if c in BINARY_CHARS:
            q = p + 1
            while q < n and t[q] in BINARY_CHARS:
                # `x := 3--4` style: a '-' directly before a digit starts a number literal
                if t[q] == '-' and q + 1 < n and t[q + 1].isdigit():
                    break
                q += 1
            return self._tok('binary', p, q)
        self.diags.append(Diag(p, p + 1, ERROR, f'Unexpected character {c!r}', 'syntax'))
        return self._tok('error', p, p + 1)

    def _tok(self, kind: str, p: int, q: int) -> Tok:
        self.pos = q
        return Tok(kind, self.text[p:q], p, q)

    def _string(self, p: int, kind: str, value_start: int | None = None) -> Tok:
        t, n = self.text, len(self.text)
        q = (value_start if value_start is not None else p) + 1
        while True:
            if q >= n:
                self.diags.append(Diag(p, n, ERROR, 'Unterminated string', 'syntax'))
                return self._tok(kind, p, n)
            ch = t[q]
            if self.ston and ch == '\\':
                q += 2
                continue
            if ch == "'":
                if not self.ston and q + 1 < n and t[q + 1] == "'":
                    q += 2
                    continue
                return self._tok(kind, p, q + 1)
            q += 1

    def _hash(self, p: int) -> Tok:
        t, n = self.text, len(self.text)
        q = p + 1
        while q < n and t[q] == '#':
            q += 1
        if q >= n:
            self.diags.append(Diag(p, q, ERROR, 'Expected literal after #', 'syntax'))
            return self._tok('error', p, q)
        c = t[q]
        if c == '(':
            return self._tok('litarray', p, q + 1)
        if c == '[':
            return self._tok('bytearray', p, q + 1)
        if c == '{':
            return self._tok('{', p, q + 1)
        if c == "'":
            return self._string(p, 'symbol', q)
        if c.isalpha() or c == '_':
            r = q
            while r < n and (t[r].isalnum() or t[r] in '_:'):
                r += 1
            return self._tok('symbol', p, r)
        if c in BINARY_CHARS:
            r = q
            while r < n and t[r] in BINARY_CHARS:
                r += 1
            return self._tok('symbol', p, r)
        self.diags.append(Diag(p, q + 1, ERROR, 'Expected literal after #', 'syntax'))
        return self._tok('error', p, q)


_NUMBER = re.compile(r'\d+(?:r[0-9A-Za-z]+)?(?:\.\d+)?(?:[edq]-?\d+)?(?:s\d*)?')


def symbol_value(tok: Tok) -> str:
    """#foo -> foo, #'a b' -> a b, #+ -> +"""
    v = tok.value.lstrip('#')
    if v.startswith("'") and v.endswith("'") and len(v) >= 2:
        v = v[1:-1].replace("''", "'").replace("\\'", "'")
    return v


def string_value(tok: Tok, ston: bool = False) -> str:
    v = tok.value[1:-1] if len(tok.value) >= 2 else ''
    return v.replace("\\'", "'").replace('\\\\', '\\') if ston else v.replace("''", "'")


# --------------------------------------------------------------------------- STON


@dataclass(slots=True)
class SVal:
    """A parsed STON value with its source span. `value` is str/number/bool/None,
    list[SVal] for lists, dict[str, SEntry] for maps."""
    kind: str  # symbol string number bool nil list map ref tagged error
    value: object
    start: int
    end: int


@dataclass(slots=True)
class SEntry:
    key: str
    key_start: int
    key_end: int
    value: SVal
    comma: tuple[int, int] | None = None  # span of the comma after this entry


def parse_ston(lx: Lexer) -> SVal:
    tok = lx.next()
    k = tok.kind
    if k == '{':
        return _ston_map(lx, tok)
    if k == '[':
        return _ston_list(lx, tok)
    if k == 'symbol':
        return SVal('symbol', symbol_value(tok), tok.start, tok.end)
    if k == 'string':
        return SVal('string', string_value(tok, ston=True), tok.start, tok.end)
    if k == 'number':
        return SVal('number', tok.value, tok.start, tok.end)
    if k == 'binary' and tok.value == '-' and lx.peek().kind == 'number':
        num = lx.next()
        return SVal('number', '-' + num.value, tok.start, num.end)
    if k == 'binary' and tok.value == '@' and lx.peek().kind == 'number':
        num = lx.next()
        return SVal('ref', num.value, tok.start, num.end)
    if k == 'ident':
        if tok.value in ('true', 'false'):
            return SVal('bool', tok.value == 'true', tok.start, tok.end)
        if tok.value == 'nil':
            return SVal('nil', None, tok.start, tok.end)
        if lx.peek().kind in ('{', '['):
            inner = parse_ston(lx)
            return SVal('tagged', (tok.value, inner), tok.start, inner.end)
    lx.diags.append(Diag(tok.start, max(tok.end, tok.start + 1), ERROR,
                         f'Expected a value, found {_describe(tok)}', 'ston'))
    return SVal('error', None, tok.start, tok.end)


def _ston_list(lx: Lexer, open_tok: Tok) -> SVal:
    items: list[SVal] = []
    if lx.peek().kind == ']':
        close = lx.next()
        return SVal('list', items, open_tok.start, close.end)
    while True:
        items.append(parse_ston(lx))
        tok = lx.next()
        if tok.kind == ']':
            return SVal('list', items, open_tok.start, tok.end)
        if tok.kind == 'binary' and tok.value == ',':
            if lx.peek().kind == ']':
                lx.diags.append(Diag(tok.start, tok.end, ERROR, "Trailing ',' before ']'",
                                     'trailing-comma'))
                close = lx.next()
                return SVal('list', items, open_tok.start, close.end)
            continue
        if tok.kind == 'eof':
            lx.diags.append(Diag(open_tok.start, open_tok.end, ERROR, "'[' is never closed", 'ston'))
            return SVal('list', items, open_tok.start, tok.end)
        lx.diags.append(Diag(items[-1].end, tok.end, ERROR,
                             f"Expected ',' or ']' after list item, found {_describe(tok)}",
                             'missing-comma' if tok.kind in ('string', 'symbol') else 'ston'))
        if tok.kind in ('string', 'symbol', 'number'):
            lx.reset(tok.start)  # treat as next item (missing comma)
            continue
        return SVal('list', items, open_tok.start, tok.end)


def _ston_map(lx: Lexer, open_tok: Tok) -> SVal:
    entries: dict[str, SEntry] = {}
    last: SEntry | None = None
    while True:
        tok = lx.next()
        if tok.kind == '}':
            return SVal('map', entries, open_tok.start, tok.end)
        if tok.kind == 'eof':
            lx.diags.append(Diag(open_tok.start, open_tok.end, ERROR, "'{' is never closed", 'ston'))
            return SVal('map', entries, open_tok.start, tok.end)
        if last is not None and last.comma is None:
            # entries must be separated by commas
            lx.diags.append(Diag(last.value.start, last.value.end, ERROR,
                                 f"Missing ',' after #{last.key} entry", 'missing-comma',
                                 data={'insert_at': last.value.end, 'text': ','}))
        if tok.kind == 'binary' and tok.value == ',':
            lx.diags.append(Diag(tok.start, tok.end, ERROR, "Unexpected ','", 'ston'))
            continue
        key_tok = tok
        if tok.kind in ('symbol', 'string', 'ident', 'keyword'):
            key = symbol_value(tok) if tok.kind == 'symbol' else (
                string_value(tok, True) if tok.kind == 'string' else tok.value)
            if key.endswith(':') and tok.kind in ('symbol', 'keyword') and lx.peek().kind != ':':
                key = key[:-1]  # `#name: #Foo` without a space before the colon
            else:
                colon = lx.next()
                if colon.kind != ':':
                    lx.diags.append(Diag(colon.start, max(colon.end, colon.start + 1), ERROR,
                                         f"Expected ':' after key, found {_describe(colon)}", 'ston'))
                    lx.reset(colon.start)
        else:
            lx.diags.append(Diag(tok.start, max(tok.end, tok.start + 1), ERROR,
                                 f'Expected a key like #name, found {_describe(tok)}', 'ston'))
            _skip_to_map_sep(lx)
            continue
        value = parse_ston(lx)
        entry = SEntry(key, key_tok.start, key_tok.end, value)
        if key in entries:
            lx.diags.append(Diag(key_tok.start, key_tok.end, ERROR, f'Duplicate key #{key}', 'ston'))
        entries[key] = entry
        last = entry
        sep = lx.peek()
        if sep.kind == 'binary' and sep.value == ',':
            lx.next()
            entry.comma = (sep.start, sep.end)
            if lx.peek().kind == '}':
                lx.diags.append(Diag(sep.start, sep.end, ERROR, "Trailing ',' before '}'",
                                     'trailing-comma', data={'delete': [sep.start, sep.end]}))
                entry.comma = None


def _skip_to_map_sep(lx: Lexer) -> None:
    depth = 0
    while True:
        tok = lx.peek()
        if tok.kind == 'eof':
            return
        if tok.kind in ('{', '['):
            depth += 1
        elif tok.kind in ('}', ']'):
            if depth == 0:
                return
            depth -= 1
        elif tok.kind == 'binary' and tok.value == ',' and depth == 0:
            lx.next()
            return
        lx.next()


def _describe(tok: Tok) -> str:
    if tok.kind == 'eof':
        return 'end of file'
    v = tok.value if len(tok.value) <= 30 else tok.value[:27] + '...'
    return repr(v)


# --------------------------------------------------------------------------- Smalltalk AST


class Node:
    __slots__ = ('start', 'end')


class Var(Node):
    __slots__ = ('name',)

    def __init__(self, name, start, end):
        self.name, self.start, self.end = name, start, end


class Lit(Node):
    __slots__ = ('kind', 'value')  # kind: string symbol char number array bytearray

    def __init__(self, kind, value, start, end):
        self.kind, self.value, self.start, self.end = kind, value, start, end


class Assign(Node):
    __slots__ = ('target', 'value')

    def __init__(self, target, value):
        self.target, self.value = target, value
        self.start, self.end = target.start, value.end


class Send(Node):
    """`parts` are the (start, end) spans of the selector tokens (one per keyword)."""
    __slots__ = ('receiver', 'selector', 'parts', 'args')

    def __init__(self, receiver, selector, parts, args, end):
        self.receiver, self.selector, self.parts, self.args = receiver, selector, parts, args
        self.start, self.end = receiver.start, end


class CascadeRef(Node):
    """Stands for the shared receiver inside a cascade; walkers don't descend into it."""
    __slots__ = ('target',)

    def __init__(self, target):
        self.target = target
        self.start, self.end = target.start, target.end


class Cascade(Node):
    __slots__ = ('receiver', 'sends')

    def __init__(self, receiver, sends, end):
        self.receiver, self.sends = receiver, sends
        self.start, self.end = receiver.start, end


class Block(Node):
    __slots__ = ('params', 'temps', 'body')

    def __init__(self, params, temps, body, start, end):
        self.params, self.temps, self.body, self.start, self.end = params, temps, body, start, end


class Return(Node):
    __slots__ = ('value',)

    def __init__(self, value, start):
        self.value, self.start, self.end = value, start, value.end


class Brace(Node):
    __slots__ = ('items',)

    def __init__(self, items, start, end):
        self.items, self.start, self.end = items, start, end


@dataclass(slots=True)
class Decl:
    name: str
    start: int
    end: int


@dataclass(slots=True)
class MethodBody:
    temps: list[Decl] = field(default_factory=list)
    temps_span: tuple[int, int] | None = None  # span of `| a b |`
    statements: list[Node] = field(default_factory=list)
    pragma_temps: list[Decl] = field(default_factory=list)  # <primitive: ... error: ec>


class ParseError(Exception):
    def __init__(self, tok: Tok, message: str):
        super().__init__(message)
        self.tok = tok
        self.message = message


class Parser:
    """Recursive-descent parser over a token list (one method body)."""

    def __init__(self, tokens: list[Tok], diags: list[Diag]):
        self.toks = tokens
        self.i = 0
        self.diags = diags

    @property
    def tok(self) -> Tok:
        return self.toks[self.i]

    def la(self, k: int = 1) -> Tok:
        j = min(self.i + k, len(self.toks) - 1)
        return self.toks[j]

    def advance(self) -> Tok:
        t = self.toks[self.i]
        if self.i < len(self.toks) - 1:
            self.i += 1
        return t

    def is_bar(self, tok: Tok | None = None) -> bool:
        tok = tok or self.tok
        return tok.kind == 'binary' and tok.value == '|'

    def error(self, message: str, tok: Tok | None = None) -> ParseError:
        return ParseError(tok or self.tok, message)

    # -- method ----------------------------------------------------------------
    def parse_method(self) -> MethodBody:
        body = MethodBody()
        self.pragmas(body)
        if self.is_bar():
            start = self.advance().start
            body.temps = self.temp_names()
            body.temps_span = (start, self.toks[self.i - 1].end)
        elif self.tok.kind == 'binary' and self.tok.value == '||':
            t = self.advance()
            body.temps_span = (t.start, t.end)
        self.pragmas(body)
        body.statements = self.statements(('eof',))
        return body

    def pragmas(self, body: MethodBody) -> None:
        while self.tok.kind == 'binary' and self.tok.value == '<' and \
                self.la().kind in ('keyword', 'ident'):
            open_tok = self.advance()
            prev_kw = None
            while True:
                t = self.tok
                if t.kind == 'eof' or (t.kind == 'binary' and t.value.startswith('>')):
                    break
                if t.kind == 'ident' and prev_kw == 'error:':
                    body.pragma_temps.append(Decl(t.value, t.start, t.end))
                prev_kw = t.value if t.kind == 'keyword' else None
                if t.kind == 'litarray':
                    self.skip_literal_array()
                    continue
                self.advance()
            if self.tok.kind == 'eof':
                self.diags.append(Diag(open_tok.start, open_tok.end, ERROR,
                                       "Pragma is missing its closing '>'", 'syntax'))
                return
            self.advance()

    def temp_names(self) -> list[Decl]:
        names = []
        while self.tok.kind == 'ident':
            t = self.advance()
            names.append(Decl(t.value, t.start, t.end))
        if self.is_bar():
            self.advance()
        else:
            self.diags.append(Diag(self.tok.start, max(self.tok.end, self.tok.start + 1), ERROR,
                                   f"Expected '|' to close temporaries, found {_describe(self.tok)}",
                                   'syntax'))
        return names

    # -- statements -----------------------------------------------------------
    def statements(self, terminators: tuple[str, ...]) -> list[Node]:
        out: list[Node] = []
        while True:
            t = self.tok
            if t.kind in terminators or t.kind == 'eof':
                return out
            if t.kind == '.':
                self.advance()
                continue
            try:
                out.append(self.statement())
            except ParseError as e:
                self.diags.append(Diag(e.tok.start, max(e.tok.end, e.tok.start + 1), ERROR,
                                       e.message, 'syntax'))
                self.sync(terminators)
                continue
            t = self.tok
            if t.kind == '.':
                self.advance()
            elif t.kind in terminators or t.kind == 'eof':
                return out
            else:
                self.diags.append(Diag(t.start, max(t.end, t.start + 1), ERROR,
                                       f"Expected '.' or end of statement, found {_describe(t)}",
                                       'syntax'))
                self.sync(terminators)

    def sync(self, terminators: tuple[str, ...]) -> None:
        """Skip to the next '.' (consumed) or terminator at the current nesting level."""
        depth = 0
        while True:
            t = self.tok
            if t.kind == 'eof':
                return
            if depth == 0 and t.kind in terminators:
                return
            if t.kind in ('(', '[', '{', 'litarray', 'bytearray'):
                depth += 1
            elif t.kind in (')', ']', '}'):
                if depth == 0:
                    self.advance()  # stray closer; drop it
                    continue
                depth -= 1
            elif t.kind == '.' and depth == 0:
                self.advance()
                return
            self.advance()

    def statement(self) -> Node:
        if self.tok.kind == '^':
            start = self.advance().start
            return Return(self.expression(), start)
        return self.expression()

    def expression(self) -> Node:
        t = self.tok
        la = self.la()
        if t.kind == 'ident' and (la.kind == 'assign' or (la.kind == 'ident' and la.value == '_')):
            # `x _ 3` is the old underscore assignment, still accepted by Squeak
            self.advance()
            self.advance()
            return Assign(Var(t.value, t.start, t.end), self.expression())
        node = self.keyword_expr()
        if self.tok.kind != ';':
            return node
        if not isinstance(node, Send):
            raise self.error('Cascade (;) must follow a message send')
        recv = node.receiver
        ref = CascadeRef(recv)
        node.receiver = ref
        sends = [node]
        while self.tok.kind == ';':
            self.advance()
            part = self.messages(ref)
            if part is ref:
                raise self.error(f'Expected a message after ";", found {_describe(self.tok)}')
            sends.append(part)
        return Cascade(recv, sends, sends[-1].end)

    def keyword_expr(self) -> Node:
        return self.messages(self.primary())

    def messages(self, node: Node) -> Node:
        while self.tok.kind == 'ident':
            t = self.advance()
            node = Send(node, t.value, [(t.start, t.end)], [], t.end)
        while self.tok.kind == 'binary':
            t = self.advance()
            arg = self.unary_expr()
            node = Send(node, t.value, [(t.start, t.end)], [arg], arg.end)
        if self.tok.kind == 'keyword':
            sel, parts, args = [], [], []
            while self.tok.kind == 'keyword':
                t = self.advance()
                sel.append(t.value)
                parts.append((t.start, t.end))
                args.append(self.binary_expr())
            node = Send(node, ''.join(sel), parts, args, args[-1].end)
        return node

    def unary_expr(self) -> Node:
        node = self.primary()
        while self.tok.kind == 'ident':
            t = self.advance()
            node = Send(node, t.value, [(t.start, t.end)], [], t.end)
        return node

    def binary_expr(self) -> Node:
        node = self.unary_expr()
        while self.tok.kind == 'binary':
            t = self.advance()
            arg = self.unary_expr()
            node = Send(node, t.value, [(t.start, t.end)], [arg], arg.end)
        return node

    def primary(self) -> Node:
        t = self.tok
        k = t.kind
        if k == 'ident':
            self.advance()
            return Var(t.value, t.start, t.end)
        if k in ('number', 'string', 'char'):
            self.advance()
            return Lit(k, t.value, t.start, t.end)
        if k == 'symbol':
            self.advance()
            return Lit('symbol', symbol_value(t), t.start, t.end)
        if k == 'binary' and t.value == '-' and self.la().kind == 'number' and self.la().start == t.end:
            self.advance()
            n = self.advance()
            return Lit('number', '-' + n.value, t.start, n.end)
        if k == 'litarray':
            end = self.skip_literal_array()
            return Lit('array', None, t.start, end)
        if k == 'bytearray':
            end = self.skip_balanced('bytearray', ']')
            return Lit('bytearray', None, t.start, end)
        if k == '(':
            self.advance()
            inner = self.expression()
            if self.tok.kind != ')':
                raise self.error(f"Expected ')' to close '(' , found {_describe(self.tok)}")
            self.advance()
            return inner
        if k == '[':
            return self.block()
        if k == '{':
            self.advance()
            items = self.statements(('}',))
            if self.tok.kind != '}':
                raise self.error("Expected '}' to close brace array", t)
            end = self.advance().end
            return Brace(items, t.start, end)
        if k == 'keyword':
            raise self.error(f'Keyword message {t.value} has no receiver')
        if k == 'assign':
            raise self.error("':=' must follow a variable name")
        raise self.error(f'Expected an expression, found {_describe(t)}')

    def block(self) -> Block:
        open_tok = self.advance()
        params: list[Decl] = []
        temps: list[Decl] = []
        while self.tok.kind == ':':
            self.advance()
            if self.tok.kind != 'ident':
                raise self.error('Expected a block parameter name after ":"')
            p = self.advance()
            params.append(Decl(p.value, p.start, p.end))
        if params:
            if self.is_bar():
                self.advance()
            elif self.tok.kind == 'binary' and self.tok.value == '||':
                self.advance()  # `[:x || t | ...]` -> end of params + start of temps
                temps = self.temp_names()
            elif self.tok.kind != ']':
                raise self.error("Expected '|' after block parameters")
        if self.is_bar():
            self.advance()
            temps = self.temp_names()
        elif self.tok.kind == 'binary' and self.tok.value == '||':
            self.advance()
        body = self.statements((']',))
        if self.tok.kind != ']':
            raise self.error("Expected ']' to close block", open_tok)
        end = self.advance().end
        return Block(params, temps, body, open_tok.start, end)

    def skip_literal_array(self) -> int:
        return self.skip_balanced('litarray', ')')

    def skip_balanced(self, opener_kind: str, closer: str) -> int:
        open_tok = self.advance()
        depth = 1
        while True:
            t = self.tok
            if t.kind == 'eof':
                self.diags.append(Diag(open_tok.start, open_tok.end, ERROR,
                                       f"Literal is missing its closing '{closer}'", 'syntax'))
                return t.end
            self.advance()
            if t.kind in ('litarray', '(', 'bytearray', '['):
                depth += 1
            elif t.kind in (')', ']'):
                depth -= 1
                if depth == 0:
                    return t.end


# --------------------------------------------------------------------------- Tonel files


@dataclass(slots=True)
class ClassDef:
    kind: str  # Class Trait Extension Package
    name: str
    name_span: tuple[int, int]
    span: tuple[int, int]
    entries: dict[str, SEntry]
    superclass: str | None = None
    superclass_span: tuple[int, int] | None = None
    inst_vars: list[Decl] = field(default_factory=list)
    class_vars: list[Decl] = field(default_factory=list)
    class_inst_vars: list[Decl] = field(default_factory=list)
    category: str | None = None
    comment: str | None = None


@dataclass(slots=True, eq=False)
class MethodDef:
    class_name: str
    class_name_span: tuple[int, int]
    class_side: bool
    selector: str
    selector_parts: list[tuple[int, int]]
    args: list[Decl]
    header_start: int
    body_open: int  # offset of '['
    body_end: int  # offset just after the closing ']'
    start: int  # start of metadata (or header)
    category: str | None
    body: MethodBody | None = None

    @property
    def side_label(self) -> str:
        return f'{self.class_name} class' if self.class_side else self.class_name


@dataclass(slots=True)
class TonelFile:
    text: str
    definition: ClassDef | None = None
    methods: list[MethodDef] = field(default_factory=list)
    diags: list[Diag] = field(default_factory=list)


_RECOVER = re.compile(r'^(?:\{|[A-Za-z_]\w*(?:\s+class)?\s*>>)', re.M)


def parse_tonel(text: str) -> TonelFile:
    f = TonelFile(text)
    lx = Lexer(text, 0, f.diags, ston=True)
    comment = None
    p = 0
    while p < len(text) and text[p].isspace():
        p += 1
    if text.startswith('"', p):
        q = p + 1
        while True:  # Tonel doubles quotes inside the class comment
            q = text.find('"', q)
            if q < 0 or not text.startswith('"', q + 1):
                break
            q += 2
        if q >= 0:
            comment = text[p + 1:q].replace('""', '"')
            lx.reset(q + 1)
    tok = lx.next()
    if tok.kind == 'ident' and tok.value in ('Class', 'Trait', 'Extension', 'Package') \
            and lx.peek().kind == '{':
        open_tok = lx.next()
        m = _ston_map(lx, open_tok)
        f.definition = _class_def(tok.value, m, tok.start, f.diags)
        f.definition.comment = comment
        if tok.value == 'Package':
            _expect_eof(lx, f)
            return f
    elif tok.kind != 'eof':
        f.diags.append(Diag(tok.start, max(tok.end, tok.start + 1), ERROR,
                            'Expected a Tonel definition: Class { ... }, Extension { ... } '
                            'or Package { ... }', 'tonel'))
        lx.reset(tok.start)
        _recover(lx, f, tok.end)
    while True:
        tok = lx.peek()
        if tok.kind == 'eof':
            return f
        start = tok.start
        category = None
        if tok.kind == '{':
            meta = _ston_map(lx, lx.next())
            cat = meta.value.get('category')
            if cat is not None and isinstance(cat.value.value, str):
                category = cat.value.value
            tok = lx.peek()
        if not _method(lx, f, start, category):
            _recover(lx, f, tok.end)


def _expect_eof(lx: Lexer, f: TonelFile) -> None:
    tok = lx.peek()
    if tok.kind != 'eof':
        f.diags.append(Diag(tok.start, len(f.text), ERROR, 'Unexpected text after definition', 'tonel'))


def _recover(lx: Lexer, f: TonelFile, after: int) -> None:
    m = _RECOVER.search(f.text, after)
    lx.reset(m.start() if m else len(f.text))


def _method(lx: Lexer, f: TonelFile, start: int, category: str | None) -> bool:
    name = lx.next()
    if name.kind != 'ident':
        f.diags.append(Diag(name.start, max(name.end, name.start + 1), ERROR,
                            f'Expected a method definition like `Foo >> bar [`, found {_describe(name)}',
                            'tonel'))
        return False
    class_side = False
    tok = lx.next()
    if tok.kind == 'ident' and tok.value == 'class':
        class_side = True
        tok = lx.next()
    if not (tok.kind == 'binary' and tok.value == '>>'):
        f.diags.append(Diag(tok.start, max(tok.end, tok.start + 1), ERROR,
                            f"Expected '>>' after class name, found {_describe(tok)}", 'tonel'))
        return False
    # selector pattern
    parts, args, sel = [], [], []
    tok = lx.next()
    if tok.kind == 'ident':
        parts.append((tok.start, tok.end))
        sel.append(tok.value)
    elif tok.kind == 'binary':
        parts.append((tok.start, tok.end))
        sel.append(tok.value)
        a = lx.next()
        if a.kind != 'ident':
            f.diags.append(Diag(a.start, max(a.end, a.start + 1), ERROR,
                                'Expected an argument name after binary selector', 'tonel'))
            return False
        args.append(Decl(a.value, a.start, a.end))
    elif tok.kind == 'keyword':
        while tok.kind == 'keyword':
            parts.append((tok.start, tok.end))
            sel.append(tok.value)
            a = lx.next()
            if a.kind != 'ident':
                f.diags.append(Diag(a.start, max(a.end, a.start + 1), ERROR,
                                    f'Expected an argument name after {tok.value}', 'tonel'))
                return False
            args.append(Decl(a.value, a.start, a.end))
            tok = lx.peek()
            if tok.kind == 'keyword':
                lx.next()
    else:
        f.diags.append(Diag(tok.start, max(tok.end, tok.start + 1), ERROR,
                            f'Expected a selector after >>, found {_describe(tok)}', 'tonel'))
        return False
    open_tok = lx.next()
    if open_tok.kind != '[':
        f.diags.append(Diag(open_tok.start, max(open_tok.end, open_tok.start + 1), ERROR,
                            f"Expected '[' to start the method body, found {_describe(open_tok)}",
                            'tonel'))
        return False
    # Collect body tokens with a Smalltalk (not STON) lexer up to the matching ']'
    body_lx = Lexer(f.text, open_tok.end, f.diags, ston=False)
    tokens: list[Tok] = []
    depth = 0
    while True:
        t = body_lx.next()
        if t.kind == 'eof':
            f.diags.append(Diag(open_tok.start, open_tok.end, ERROR,
                                f"Method body of {''.join(sel)} is never closed with ']'", 'tonel'))
            end = t.end
            break
        if t.kind in ('[', 'bytearray'):
            depth += 1
        elif t.kind == ']':
            if depth == 0:
                end = t.end
                break
            depth -= 1
        tokens.append(t)
    tokens.append(Tok('eof', '', tokens[-1].end if tokens else open_tok.end,
                      tokens[-1].end if tokens else open_tok.end))
    m = MethodDef(name.value, (name.start, name.end), class_side, ''.join(sel), parts, args,
                  name.start, open_tok.start, end, start, category)
    m.body = Parser(tokens, f.diags).parse_method()
    f.methods.append(m)
    lx.reset(end)
    return True


_KNOWN_KEYS = {
    'Class': {'name', 'superclass', 'instVars', 'classVars', 'classInstVars', 'pools', 'category',
              'package', 'tag', 'type', 'comment', 'traits', 'classTraits', 'traitComposition',
              'classTraitComposition', 'squeak_changestamp', 'commentStamp'},
    'Trait': {'name', 'instVars', 'classInstVars', 'category', 'package', 'tag', 'traits',
              'classTraits', 'traitComposition', 'classTraitComposition', 'squeak_changestamp',
              'comment', 'commentStamp'},
    'Extension': {'name'},
    'Package': {'name', 'squeak_changestamp', 'tag', 'tags'},
}


def _class_def(kind: str, m: SVal, start: int, diags: list[Diag]) -> ClassDef:
    entries: dict[str, SEntry] = m.value  # type: ignore[assignment]
    name_e = entries.get('name')
    if name_e is None or not isinstance(name_e.value.value, str):
        diags.append(Diag(start, start + len(kind), ERROR, f'{kind} definition needs a #name', 'tonel'))
        cd = ClassDef(kind, '', (start, start + len(kind)), (start, m.end), entries)
    else:
        cd = ClassDef(kind, name_e.value.value, (name_e.value.start, name_e.value.end),
                      (start, m.end), entries)
    for key, e in entries.items():
        if key not in _KNOWN_KEYS[kind]:
            diags.append(Diag(e.key_start, e.key_end, WARNING,
                              f'Unknown key #{key} in {kind} definition', 'tonel-key'))
    sup = entries.get('superclass')
    if sup is not None:
        if sup.value.kind in ('symbol', 'string'):
            cd.superclass = sup.value.value  # type: ignore[assignment]
            cd.superclass_span = (sup.value.start, sup.value.end)
        elif sup.value.kind != 'nil':
            diags.append(Diag(sup.value.start, sup.value.end, ERROR, '#superclass must be a symbol', 'tonel'))
    elif kind == 'Class' and cd.name not in ('ProtoObject',):
        diags.append(Diag(*cd.name_span, ERROR, 'Class definition needs a #superclass', 'tonel'))
    cd.inst_vars = _names(entries.get('instVars'), diags)
    cd.class_vars = _names(entries.get('classVars'), diags)
    cd.class_inst_vars = _names(entries.get('classInstVars'), diags)
    cat = entries.get('category')
    if cat is not None and isinstance(cat.value.value, str):
        cd.category = cat.value.value
    return cd


def _names(e: SEntry | None, diags: list[Diag]) -> list[Decl]:
    if e is None:
        return []
    if e.value.kind != 'list':
        diags.append(Diag(e.value.start, e.value.end, ERROR, f'#{e.key} must be a list of names', 'tonel'))
        return []
    out = []
    for item in e.value.value:  # type: ignore[union-attr]
        if item.kind in ('string', 'symbol') and isinstance(item.value, str):
            # point the span at the name inside the quotes
            off = 1 if item.kind == 'string' else (2 if item.value and
                                                   item.end - item.start == len(item.value) + 3 else 1)
            out.append(Decl(item.value, item.start + off, item.start + off + len(item.value)))
        elif item.kind != 'error':
            diags.append(Diag(item.start, item.end, ERROR, 'Expected a variable name string', 'tonel'))
    return out
