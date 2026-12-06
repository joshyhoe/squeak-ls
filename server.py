#!/usr/bin/env python3
"""smalltalk-ls: a small language server for Squeak/Pharo Tonel (.st) files.

Pure Python standard library, speaks LSP over stdio.

    python3 server.py              run as language server (what Neovim starts)
    python3 server.py --check DIR  print diagnostics for every .st file under DIR
    python3 server.py --format [--diff|--write] PATH...  format .st files (default: show diff)
"""
from __future__ import annotations

import bisect
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections import deque
from contextlib import nullcontext as _nullcontext
from urllib.parse import quote, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from analysis import PSEUDO, SEVERITY_NAME, Analysis, Image, Occ, Workspace  # noqa: E402
from tonel import ERROR, Lexer, MethodDef  # noqa: E402
from formatting import FormattingMixin  # noqa: E402
from features import FeaturesMixin  # noqa: E402

VERSION = '0.1.0'
IMAGE_DUMP = os.environ.get('SMALLTALK_LS_IMAGE_DUMP') or os.path.join(HERE, 'image.txt')

# LSP enums
SYM_CLASS, SYM_METHOD, SYM_FIELD, SYM_CONSTANT, SYM_PACKAGE = 5, 6, 8, 14, 4
CI_METHOD, CI_FIELD, CI_VARIABLE, CI_CLASS, CI_KEYWORD, CI_CONSTANT = 2, 5, 6, 7, 14, 21
OPERAND_END = {'ident', 'number', 'string', 'char', 'symbol', ')', ']', '}'}

# JSON-RPC / LSP error codes
INVALID_REQUEST, METHOD_NOT_FOUND, INTERNAL_ERROR = -32600, -32601, -32603
SERVER_NOT_INITIALIZED, REQUEST_CANCELLED = -32002, -32800

# Diagnostics are published once edits have been quiet for DEBOUNCE seconds: open documents
# first, then the rest of the workspace (one file at a time, pausing whenever a message
# arrives). Without client-side file watching the disk is polled every POLL_INTERVAL seconds.
DEBOUNCE = float(os.environ.get('SMALLTALK_LS_DEBOUNCE') or 0.15)
POLL_INTERVAL = float(os.environ.get('SMALLTALK_LS_POLL') or 3.0)
WATCHED_POLL_INTERVAL = 30.0


def path_to_uri(path: str) -> str:
    return 'file://' + quote(path)


def uri_to_path(uri: str) -> str:
    """Path of a file:// URI. Other schemes (untitled:, fugitive://, ...) come back unchanged:
    they never match a workspace file, so such documents are simply not analyzed."""
    u = urlparse(uri)
    if u.scheme not in ('file', ''):
        return uri
    return os.path.normpath(unquote(u.path))


def is_file_path(path: str) -> bool:
    return os.path.isabs(path)


class LineIndex:
    def __init__(self, text: str, utf16: bool):
        self.text = text
        self.utf16 = utf16
        self.starts = [0] + [m.end() for m in re.finditer('\n', text)]

    def pos(self, offset: int) -> dict:
        offset = max(0, min(offset, len(self.text)))
        line = bisect.bisect_right(self.starts, offset) - 1
        col = offset - self.starts[line]
        if self.utf16:
            seg = self.text[self.starts[line]:offset]
            col += sum(1 for c in seg if ord(c) > 0xFFFF)
        return {'line': line, 'character': col}

    def offset(self, pos: dict) -> int:
        line = pos.get('line', 0)
        if line >= len(self.starts):
            return len(self.text)
        start = self.starts[line]
        end = self.starts[line + 1] - 1 if line + 1 < len(self.starts) else len(self.text)
        ch = pos.get('character', 0)
        if not self.utf16:
            return min(start + ch, end)
        units = 0
        i = start
        while i < end and units < ch:
            units += 2 if ord(self.text[i]) > 0xFFFF else 1
            i += 1
        return i

    def range(self, start: int, end: int) -> dict:
        return {'start': self.pos(start), 'end': self.pos(end)}


class Server(FormattingMixin, FeaturesMixin):
    def __init__(self) -> None:
        self.ws: Workspace | None = None
        self.open: dict[str, int] = {}  # path -> client version
        self.utf16 = True
        self.snippets = False
        self.published: dict[str, list] = {}
        self.dirty = False  # diagnostics may be outdated (set by mark_dirty)
        self.running = True
        self.initialized = False
        self.shutdown_requested = False
        self.out_lock = threading.Lock()
        self._lines: dict[str, LineIndex] = {}
        self.pending: dict[str, str] = {}  # path -> text from didChange, not parsed yet
        self.last_change = 0.0
        self.next_poll = 0.0
        self.watching = False  # client watches *.st files for us (no fast polling needed)
        self.can_watch = False
        self.cancelled: set = set()  # request ids cancelled by the client ($/cancelRequest)
        self.queue: queue.Queue | None = None
        self._todo: deque[str] = deque()  # paths whose diagnostics still need checking
        self._pub: dict[str, tuple] = {}  # path -> ws.analysis_stamp() of the published diagnostics
        self._req_id = 0
        self._callbacks: dict = {}  # id of a request we sent -> callback(result, error)

    # ------------------------------------------------------------------ transport
    def send(self, msg: dict) -> None:
        body = json.dumps(msg, ensure_ascii=False).encode('utf-8', 'replace')
        with self.out_lock:
            try:
                sys.stdout.buffer.write(b'Content-Length: %d\r\n\r\n' % len(body) + body)
                sys.stdout.buffer.flush()
            except (BrokenPipeError, ValueError):
                os._exit(1)  # the client is gone

    def notify(self, method: str, params) -> None:
        self.send({'jsonrpc': '2.0', 'method': method, 'params': params})

    def request(self, method: str, params, callback=None) -> None:
        """Send a request to the client; callback(result, error) runs when it answers."""
        self._req_id += 1
        rid = f'smalltalk-ls-{self._req_id}'
        if callback is not None:
            self._callbacks[rid] = callback
        self.send({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})

    def reply_error(self, mid, code: int, message: str) -> None:
        self.send({'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}})

    def reader(self, q: queue.Queue) -> None:
        """Reader thread: only parses frames and queues them (cancellations are noted
        right away, so queued requests the client gave up on are skipped)."""
        inp = sys.stdin.buffer
        while True:
            length = None
            while True:
                line = inp.readline()
                if not line:
                    q.put(None)
                    return
                line = line.strip()
                if not line:
                    break
                k, _, v = line.partition(b':')
                if k.strip().lower() == b'content-length':
                    try:
                        length = int(v.strip())
                    except ValueError:
                        length = None
            if length is None:
                continue
            body = inp.read(length)
            if len(body) < length:
                q.put(None)
                return
            try:
                msg = json.loads(body)
            except ValueError:
                print('smalltalk-ls: ignoring malformed message', file=sys.stderr)
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get('method') == '$/cancelRequest':
                cid = (msg.get('params') or {}).get('id')
                if cid is not None:
                    if len(self.cancelled) > 1000:
                        self.cancelled.clear()
                    self.cancelled.add(cid)
                continue
            q.put(msg)

    def serve(self) -> None:
        """Main loop. All analysis runs on this thread; between messages it publishes
        diagnostics (debounced, in small steps) and polls the disk."""
        q: queue.Queue = queue.Queue()
        self.queue = q
        threading.Thread(target=self.reader, args=(q,), daemon=True).start()
        while self.running:
            timeout = self.idle_timeout()
            try:
                msg = q.get(timeout=timeout) if timeout is None or timeout > 0 else q.get_nowait()
            except queue.Empty:
                try:
                    self.idle()
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                continue
            if msg is None:  # client went away (without exit notification)
                os._exit(0 if self.shutdown_requested else 1)
            try:
                self.dispatch(msg)
            except Exception:  # e.g. an unhashable id
                traceback.print_exc(file=sys.stderr)

    def dispatch(self, msg: dict) -> None:
        method = msg.get('method')
        mid = msg.get('id')
        if method is None:  # a response to a request we sent
            cb = self._callbacks.pop(mid, None)
            if cb is not None:
                try:
                    cb(msg.get('result'), msg.get('error'))
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            return
        if mid is not None and mid in self.cancelled:
            self.cancelled.discard(mid)
            self.reply_error(mid, REQUEST_CANCELLED, 'Request cancelled')
            return
        if method != 'exit':
            if self.ws is None and method != 'initialize':
                if mid is not None:
                    self.reply_error(mid, SERVER_NOT_INITIALIZED, 'Server not initialized')
                return
            if self.shutdown_requested or (method == 'initialize' and self.ws is not None):
                if mid is not None:
                    self.reply_error(mid, INVALID_REQUEST, f'Unexpected {method}')
                return
        handler = getattr(self, 'on_' + method.replace('/', '_').replace('$', 'S'), None)
        try:
            if handler is None:
                if mid is not None:
                    self.reply_error(mid, METHOD_NOT_FOUND, f'Unhandled: {method}')
                return
            if mid is not None:
                self.sync_pending()  # requests see the latest text
            result = handler(msg.get('params') or {})
            if mid is not None:
                self.send({'jsonrpc': '2.0', 'id': mid, 'result': result})
        except Exception as e:  # never die on a bad request
            traceback.print_exc(file=sys.stderr)
            if mid is not None:
                self.reply_error(mid, INTERNAL_ERROR, f'{type(e).__name__}: {e}')
        finally:
            if mid is not None:
                self.cancelled.discard(mid)

    # ------------------------------------------------------------------ scheduling
    def mark_dirty(self, debounce: bool = True) -> None:
        """Something changed: re-check diagnostics once edits have been quiet for DEBOUNCE."""
        self.dirty = True
        self.last_change = time.monotonic() if debounce else 0.0

    def sync_pending(self) -> None:
        """Parse/index the texts of didChange notifications received so far."""
        while self.pending:
            path, text = self.pending.popitem()
            self.ws.set_text(path, text)

    def idle_timeout(self) -> float | None:
        """How long to wait for a message before doing background work (None: forever)."""
        if not self.initialized or self.ws is None or self.shutdown_requested:
            return None
        now = time.monotonic()
        if self.dirty:
            return max(0.0, self.last_change + DEBOUNCE - now)
        if self._todo:
            return 0.0
        return max(0.0, self.next_poll - now)

    def idle(self) -> None:
        """Called when no message is waiting: publish diagnostics, poll the disk."""
        if not self.initialized or self.ws is None:
            return
        now = time.monotonic()
        if self.dirty:
            if now < self.last_change + DEBOUNCE:
                return
            self.dirty = False
            self.sync_pending()
            self._todo = self.publish_order()
        if self._todo:
            q = self.queue
            while self._todo:
                self.publish(self._todo.popleft())
                if q is not None and not q.empty():
                    return  # handle the message first, then continue
            return
        if now >= self.next_poll and self.poll_disk():
            self.mark_dirty(debounce=False)

    def publish_order(self) -> deque[str]:
        """Paths whose published diagnostics may be outdated: open documents first."""
        ws = self.ws
        first = [p for p in self.open if p in ws.files]
        rest = [p for p in ws.files if p not in self.open]
        gone = [p for p in self.published if p not in ws.files]
        out = deque()
        for p in first + rest:
            if self._pub.get(p) != ws.analysis_stamp(p):
                out.append(p)
        out.extend(gone)
        return out

    def lsp_diagnostics(self, path: str) -> list[dict]:
        li = self.lines(path)
        diags = []
        for d in sorted(self.ws.analysis(path).diags, key=lambda d: (d.start, d.severity)):
            item = {'range': li.range(d.start, d.end), 'severity': d.severity,
                    'message': d.message, 'source': 'smalltalk-ls'}
            if d.code:
                item['code'] = d.code
            if d.unnecessary:
                item['tags'] = [1]
            diags.append(item)
        return diags

    def publish(self, path: str) -> None:
        """Publish diagnostics for `path` if they changed since the last time."""
        ws = self.ws
        sf = ws.files.get(path)
        if sf is None:
            self._pub.pop(path, None)
            self._lines.pop(path, None)
            if self.published.pop(path, None) is not None:
                self.notify('textDocument/publishDiagnostics',
                            {'uri': path_to_uri(path), 'diagnostics': []})
            return
        stamp = ws.analysis_stamp(path)
        if self._pub.get(path) == stamp:
            return
        self._pub[path] = stamp
        try:
            diags = self.lsp_diagnostics(path)
        except Exception:  # a checker bug must not take the server down
            traceback.print_exc(file=sys.stderr)
            return
        if self.published.get(path) != diags:
            self.published[path] = diags
            self.notify('textDocument/publishDiagnostics', {'uri': path_to_uri(path), 'diagnostics': diags})
    # ------------------------------------------------------------------ helpers
    def lines(self, path: str) -> LineIndex:
        sf = self.ws.files[path]
        li = self._lines.get(path)
        if li is None or li.text is not sf.text:
            li = LineIndex(sf.text, self.utf16)
            self._lines[path] = li
        return li

    def loc(self, path: str, start: int, end: int) -> dict:
        return {'uri': path_to_uri(path), 'range': self.lines(path).range(start, end)}

    def doc_at(self, params: dict) -> tuple[str, int] | None:
        path = uri_to_path(params['textDocument']['uri'])
        if path not in self.ws.files:
            return None
        return path, self.lines(path).offset(params['position'])

    def occ_at(self, params: dict) -> tuple[str, Analysis, Occ] | None:
        at = self.doc_at(params)
        if at is None:
            return None
        path, off = at
        a = self.ws.analysis(path)
        o = a.occ_at(off)
        return (path, a, o) if o else None

    def flush(self) -> None:
        """Publish all outdated diagnostics right now (normally idle() does this in steps)."""
        if not self.initialized or self.ws is None:
            return
        self.dirty = False
        self.sync_pending()
        self._todo = self.publish_order()
        while self._todo:
            self.publish(self._todo.popleft())

    # ------------------------------------------------------------------ lifecycle
    def on_initialize(self, params: dict) -> dict:
        root = None
        folders = params.get('workspaceFolders') or []
        if folders:
            root = uri_to_path(folders[0]['uri'])
        elif params.get('rootUri'):
            root = uri_to_path(params['rootUri'])
        elif params.get('rootPath'):
            root = params['rootPath']
        if root is not None and not is_file_path(root):
            root = None
        root = os.path.normpath(root) if root else None
        caps = params.get('capabilities') or {}
        encodings = (caps.get('general') or {}).get('positionEncodings') or []
        # utf-32 (code points) is what Python strings index by; utf-16 is the mandatory default
        self.utf16 = 'utf-32' not in encodings
        self.can_watch = bool(((caps.get('workspace') or {}).get('didChangeWatchedFiles') or {})
                              .get('dynamicRegistration'))
        self.snippets = bool(caps.get('textDocument', {}).get('completion', {})
                             .get('completionItem', {}).get('snippetSupport'))
        image = Image.load(IMAGE_DUMP)
        if not image.loaded:
            print(f'smalltalk-ls: no image dump at {IMAGE_DUMP}; run dump-image.sh for '
                  f'image-aware checks', file=sys.stderr)
        self.ws = Workspace(root, image)
        return {
            'capabilities': {
                'positionEncoding': 'utf-16' if self.utf16 else 'utf-32',
                'textDocumentSync': {'openClose': True, 'change': 2, 'save': {'includeText': False}},
                'hoverProvider': True,
                'definitionProvider': True,
                'referencesProvider': True,
                'documentHighlightProvider': True,
                'documentSymbolProvider': True,
                'workspaceSymbolProvider': True,
                'completionProvider': {'triggerCharacters': [], 'resolveProvider': False},
                'codeActionProvider': {'codeActionKinds': ['quickfix']},
                'renameProvider': {'prepareProvider': True},
                **self.extra_capabilities(),
            },
            'serverInfo': {'name': 'smalltalk-ls', 'version': VERSION},
        }

    def on_initialized(self, params: dict) -> None:
        self.initialized = True
        self.poll_disk()
        self.mark_dirty(debounce=False)
        if self.can_watch:
            self.request('client/registerCapability', {'registrations': [{
                'id': 'smalltalk-ls-watch-st', 'method': 'workspace/didChangeWatchedFiles',
                'registerOptions': {'watchers': [{'globPattern': '**/*.st'}]}}]},
                self._watch_registered)

    def _watch_registered(self, result, error) -> None:
        if error is None:
            self.watching = True
            self.next_poll = time.monotonic() + WATCHED_POLL_INTERVAL

    def poll_disk(self) -> bool:
        """Re-scan the project for changed files. Slow scans (huge trees) poll less often."""
        t = time.monotonic()
        changed = bool(self.ws.scan_disk(set(self.open)))
        took = time.monotonic() - t
        self.next_poll = time.monotonic() + max(
            WATCHED_POLL_INTERVAL if self.watching else POLL_INTERVAL, 50 * took)
        return changed

    def on_shutdown(self, params) -> None:
        self.shutdown_requested = True
        return None

    def on_exit(self, params) -> None:
        sys.stdout.flush()
        os._exit(0 if self.shutdown_requested else 1)

    def on_S_cancelRequest(self, params) -> None:
        return None  # handled by the reader thread

    # ------------------------------------------------------------------ sync
    def on_textDocument_didOpen(self, params: dict) -> None:
        doc = params['textDocument']
        path = uri_to_path(doc['uri'])
        if not is_file_path(path):
            return  # untitled:, fugitive://, ... buffers are not analyzed
        self.open[path] = doc.get('version', 0)
        self.pending.pop(path, None)
        self.ws.set_text(path, doc.get('text', ''))
        self.mark_dirty()

    def on_textDocument_didChange(self, params: dict) -> None:
        """Incremental (or full) sync. The text is only re-parsed when it is needed: by
        the next request, or once typing has paused (see idle())."""
        doc = params['textDocument']
        path = uri_to_path(doc['uri'])
        if path not in self.open:
            return
        text = self.pending.get(path)
        if text is None:
            sf = self.ws.files.get(path)
            text = sf.text if sf is not None else ''
        for ch in params.get('contentChanges') or []:
            rng = ch.get('range')
            if rng is None:
                text = ch.get('text', '')
                continue
            li = LineIndex(text, self.utf16)
            s, e = li.offset(rng['start']), li.offset(rng['end'])
            if e < s:
                s, e = e, s
            text = text[:s] + ch.get('text', '') + text[e:]
        self.open[path] = doc.get('version') or self.open[path]
        self.pending[path] = text
        self.mark_dirty()

    def on_textDocument_didSave(self, params: dict) -> None:
        self.next_poll = 0.0  # saving often goes with other changes on disk: look soon

    def on_textDocument_didClose(self, params: dict) -> None:
        path = uri_to_path(params['textDocument']['uri'])
        if path not in self.open:
            return
        del self.open[path]
        self.pending.pop(path, None)
        if self.ws.in_root(path) and path.endswith('.st'):
            self.ws.read_disk(path)  # back to what is saved (or gone, if deleted meanwhile)
        else:
            self.ws.remove(path)  # opened from outside the project: forget it again
        self.mark_dirty()

    def on_workspace_didChangeWatchedFiles(self, params: dict) -> None:
        changes = [uri_to_path(c.get('uri', '')) for c in params.get('changes') or []]
        if not changes or any(not p.endswith('.st') for p in changes):
            self.poll_disk()  # e.g. a directory was moved or deleted
        else:
            with self.ws.batch() if len(changes) > 1 else _nullcontext():
                for p in changes:
                    if p not in self.open and self.ws.in_root(p):
                        self.ws.read_disk(p)
        self.mark_dirty()

    def on_workspace_didChangeConfiguration(self, params: dict) -> None:
        return None

    # ------------------------------------------------------------------ hover
    def on_textDocument_hover(self, params: dict):
        hit = self.occ_at(params)
        if hit is None:
            return None
        path, a, o = hit
        md = self.describe(path, a, o)
        if not md:
            return None
        return {'contents': {'kind': 'markdown', 'value': md},
                'range': self.lines(path).range(o.start, o.end)}

    def describe(self, path: str, a: Analysis, o: Occ) -> str | None:
        ws = self.ws
        if o.kind == 'local':
            kind = {'arg': 'argument', 'temp': 'temporary variable',
                    'blockarg': 'block parameter'}[o.binding.kind]
            return f'**{kind}** `{o.name}`'
        if o.kind == 'pseudo':
            return f'`{o.name}`: {PSEUDO[o.name]}'
        if o.kind == 'field':
            ci = ws.class_info(o.owner)
            kind = 'instance variable'
            if ci is not None:
                if o.name in ci.cvars:
                    kind = 'class variable'
                elif o.name in ci.civars and o.name not in ci.ivars:
                    kind = 'class-instance variable'
            return f'**{kind}** `{o.name}` of `{o.owner}`'
        if o.kind == 'class':
            return self.describe_class(o.name)
        if o.kind == 'global':
            return f'**global** `{o.name}`'
        if o.kind == 'undeclared':
            return f'**undeclared** `{o.name}`'
        if o.kind in ('selector', 'symbol'):
            return self.describe_selector(o)
        return None

    def describe_class(self, name: str) -> str:
        ws = self.ws
        ci = ws.class_info(name)
        if ci is None:
            return f'**class** `{name}`'
        chain, complete = ws.chain(name)
        names = [c.name for c in chain]
        if not complete:
            names.append('?')
        out = ['```smalltalk\n' + ' < '.join(names[:10]) + (' < ...' if len(names) > 10 else '') + '\n```']
        where = f'`{os.path.relpath(ci.path, ws.root)}`' if ci.path and ws.root else ci.source
        out.append(f'category `{ci.category or "-"}` · {where}')
        for label, vs in (('instVars', ci.ivars), ('classVars', ci.cvars), ('classInstVars', ci.civars)):
            if vs:
                out.append(f'{label}: ' + ' '.join(f'`{v}`' for v in vs))
        if ci.comment:
            out.append('\n' + ci.comment)
        return '\n\n'.join(out)

    def describe_selector(self, o: Occ) -> str:
        ws = self.ws
        sel = o.name
        out = [f'**#{sel}**']
        shown: MethodDef | None = None
        if o.kind == 'selector' and o.recv:
            cls, side, _ = o.recv
            owner = ws.chain_selectors(cls, side).get(sel)
            label = f'{cls} class' if side == 'class' else cls
            if owner:
                out.append(f'receiver `{label}` → implemented in `{owner}`')
                hit = ws.lookup_method(cls, side, sel)
                if hit:
                    shown = hit[0]
            else:
                out.append(f'receiver `{label}` → **not understood**')
        elif o.decl and o.method is not None:
            shown = o.method
        impls = ws.implementors.get(sel, [])
        if impls:
            labels = sorted({m.side_label for m, _ in impls})
            more = f' (+{len(labels) - 8} more)' if len(labels) > 8 else ''
            out.append('workspace: ' + ', '.join(f'`{x}`' for x in labels[:8]) + more)
        if ws.image.loaded:
            n = sum(1 for c in ws.image.classes.values()
                    if (sel in c.isel or sel in c.ksel) and not ws._stale(c))
            if n:
                out.append(f'image: {n} implementor{"s" if n != 1 else ""}')
        if not impls and not (ws.image.loaded and sel in ws.image.selectors):
            out.append('_no implementors found_')
        if shown is None and len(impls) == 1:
            shown = impls[0][0]
        if shown is not None:
            snippet = self.method_snippet(shown)
            if snippet:
                out.append('```smalltalk\n' + snippet + '\n```')
        return '\n\n'.join(out)

    def method_snippet(self, m: MethodDef) -> str:
        for path, sf in self.ws.files.items():
            if m in sf.tonel.methods:
                text = sf.text
                header = ' '.join(text[m.header_start:m.body_open].split())
                body = text[m.body_open + 1:m.body_end - 1].strip()
                comment = ''
                if body.startswith('"'):
                    end = body.find('"', 1)
                    if end > 0:
                        comment = '\n\t' + body[:end + 1]
                return header + comment
        return ''

    # ------------------------------------------------------------------ navigation
    def field_decl(self, owner: str, name: str):
        hit = self.ws.ws_classes.get(owner)
        if hit is None:
            return None
        d, path = hit
        for v in d.inst_vars + d.class_vars + d.class_inst_vars:
            if v.name == name:
                return path, v.start, v.end
        return None

    def method_loc(self, m: MethodDef, path: str) -> dict:
        return self.loc(path, m.selector_parts[0][0], m.selector_parts[-1][1])

    def on_textDocument_definition(self, params: dict):
        hit = self.occ_at(params)
        if hit is None:
            return None
        path, a, o = hit
        ws = self.ws
        if o.kind == 'local':
            return self.loc(path, o.binding.start, o.binding.end)
        if o.kind == 'field':
            decl = self.field_decl(o.owner, o.name)
            return self.loc(*decl) if decl else None
        if o.kind == 'class':
            hit2 = ws.ws_classes.get(o.name)
            if hit2:
                d, p = hit2
                return self.loc(p, *d.name_span)
            return None
        if o.kind in ('selector', 'symbol'):
            impls = ws.implementors.get(o.name, [])
            if o.kind == 'selector' and o.recv:
                cls, side, how = o.recv
                found = ws.lookup_method(cls, side, o.name)
                picks = [found] if found else []
                if how == 'self':
                    sub = {c for c in self._subclasses(cls)}
                    picks += [(m, p) for m, p in impls
                              if m.class_name in sub and m.class_side == (side == 'class')]
                if picks:
                    impls = picks
            elif o.decl:
                others = [(m, p) for m, p in impls if m is not o.method]
                impls = others or impls
            return [self.method_loc(m, p) for m, p in impls] or None
        return None

    def _subclasses(self, name: str) -> set[str]:
        out, todo = set(), list(self.ws.subclasses.get(name, []))
        while todo:
            c = todo.pop()
            if c not in out:
                out.add(c)
                todo.extend(self.ws.subclasses.get(c, []))
        return out

    def references(self, path: str, o: Occ, include_decl: bool, only_path: str | None = None):
        """Yield (path, start, end) for all occurrences of the thing `o` refers to."""
        ws = self.ws
        if o.kind == 'local':
            for x in ws.analysis(path).occs:
                if x.kind == 'local' and x.binding is o.binding and (include_decl or not x.decl):
                    yield path, x.start, x.end
            return
        paths = [only_path] if only_path else list(ws.files)
        for p in paths:
            for x in ws.analysis(p).occs:
                if x.decl and not include_decl:
                    continue
                if o.kind in ('selector', 'symbol'):
                    if x.kind in ('selector', 'symbol') and x.name == o.name:
                        yield p, x.start, x.end
                elif o.kind == 'field':
                    if x.kind == 'field' and x.name == o.name and x.owner == o.owner:
                        yield p, x.start, x.end
                elif o.kind in ('class', 'global', 'undeclared'):
                    if x.kind == o.kind and x.name == o.name:
                        yield p, x.start, x.end

    def on_textDocument_references(self, params: dict):
        hit = self.occ_at(params)
        if hit is None:
            return None
        path, a, o = hit
        incl = (params.get('context') or {}).get('includeDeclaration', True)
        return [self.loc(*r) for r in self.references(path, o, incl)]

    def on_textDocument_documentHighlight(self, params: dict):
        hit = self.occ_at(params)
        if hit is None or hit[2].kind == 'pseudo':
            return None
        path, a, o = hit
        return [{'range': self.lines(p).range(s, e), 'kind': 1}
                for p, s, e in self.references(path, o, True, only_path=path)]

    # ------------------------------------------------------------------ symbols
    def on_textDocument_documentSymbol(self, params: dict):
        path = uri_to_path(params['textDocument']['uri'])
        sf = self.ws.files.get(path)
        if sf is None:
            return []
        li = self.lines(path)
        children = []
        d = sf.tonel.definition
        if d is not None:
            for v, what in ([(v, 'instance variable') for v in d.inst_vars]
                            + [(v, 'class-instance variable') for v in d.class_inst_vars]):
                r = li.range(v.start, v.end)
                children.append({'name': v.name, 'detail': what, 'kind': SYM_FIELD,
                                 'range': r, 'selectionRange': r})
            for v in d.class_vars:  # Property, not Constant: LazyVim's symbol filter hides Constant
                r = li.range(v.start, v.end)
                children.append({'name': v.name, 'detail': 'class variable', 'kind': 7,
                                 'range': r, 'selectionRange': r})
        for m in sf.tonel.methods:
            children.append({
                'name': ('class >> ' if m.class_side else '') + m.selector,
                'detail': m.category or '',
                'kind': SYM_METHOD,
                'range': li.range(m.start, m.body_end),
                'selectionRange': li.range(m.selector_parts[0][0], m.selector_parts[-1][1]),
            })
        if d is None:
            return children
        return [{
            'name': d.name or '?', 'detail': d.superclass or d.kind,
            'kind': SYM_PACKAGE if d.kind == 'Package' else SYM_CLASS,
            'range': li.range(0, len(sf.text)), 'selectionRange': li.range(*d.name_span),
            'children': children,
        }]

    # workspace/symbol (fuzzy matching) lives in features.py

    # ------------------------------------------------------------------ completion
    def on_textDocument_completion(self, params: dict):
        at = self.doc_at(params)
        if at is None:
            return None
        path, off = at
        ws = self.ws
        sf = ws.files[path]
        text = sf.text
        m = next((m for m in sf.tonel.methods if m.body_open < off < m.body_end), None)
        if m is None:
            return None
        ps = off
        while ps > 0 and (text[ps - 1].isalnum() or text[ps - 1] == '_'):
            ps -= 1
        prefix = text[ps:off]
        lx = Lexer(text, m.body_open + 1, [])
        toks = []
        while True:
            t = lx.next()
            if t.kind == 'eof' or t.start >= ps:
                break
            toks.append(t)
        prev = toks[-1] if toks else None
        if prev is not None and prev.kind == ':':
            return None  # naming a block parameter
        rng = self.lines(path).range(ps, off)
        side = 'class' if m.class_side else 'instance'
        if prev is not None and prev.kind in OPERAND_END:
            before = toks[-2] if len(toks) >= 2 else None
            starts_expr = before is None or before.kind not in OPERAND_END
            rtype = None
            if starts_expr and prev.kind == 'ident':
                n = prev.value
                if n == 'self':
                    rtype = (m.class_name, side)
                elif n == 'super':
                    ci = ws.class_info(m.class_name)
                    if ci and ci.superclass:
                        rtype = (ci.superclass, side)
                elif n[:1].isupper() and ws.class_info(n) is not None:
                    rtype = (n, 'class')
            elif starts_expr and prev.kind == 'string':
                rtype = ('ByteString', 'instance')
            return self.selector_items(prefix, rng, rtype)
        return self.variable_items(path, m, off, prefix, rng)

    def selector_items(self, prefix: str, rng: dict, rtype):
        ws = self.ws
        depth: dict[str, int] = {}
        if rtype:
            pool = ws.chain_selectors(*rtype)
            for i, ci in enumerate(ws.chain(rtype[0])[0]):
                depth[f'{ci.name} class' if rtype[1] == 'class' else ci.name] = i
        else:
            pool = {s: 'workspace' for s in ws.implementors}
            for s in ws.image.selectors:
                pool.setdefault(s, 'image')
        p = prefix.lower()
        scored = []
        for s, owner in pool.items():
            if not (s[0].isalpha() or s[0] == '_'):
                continue
            sl = s.lower()
            if sl.startswith(p):
                rank = 0
            elif len(p) >= 3 and p in sl:
                rank = 1
            else:
                continue
            if rtype:
                local = depth.get(owner, 99)
            else:
                local = 0 if owner == 'workspace' else 1
            scored.append((rank, local, s, owner))
        scored.sort()
        items = []
        for rank, local, s, owner in scored[:300]:
            items.append({
                'label': s, 'kind': CI_METHOD, 'detail': owner, 'filterText': s,
                'sortText': f'{rank}{local:03d}{s}',
                **self.selector_insert(s, rng),
            })
        return {'isIncomplete': len(scored) > 300 or len(prefix) < 2, 'items': items}

    def selector_insert(self, sel: str, rng: dict) -> dict:
        if ':' not in sel:
            return {'textEdit': {'range': rng, 'newText': sel}}
        kws = sel.split(':')[:-1]
        if not self.snippets:
            return {'textEdit': {'range': rng, 'newText': kws[0] + ': '}}
        args = None
        for m, _ in self.ws.implementors.get(sel, []):
            args = [a.name for a in m.args]
            break
        parts = []
        for i, k in enumerate(kws):
            ph = args[i] if args and i < len(args) else f'arg{i + 1}'
            parts.append(f'{k}: ${{{i + 1}:{ph}}}')
        return {'textEdit': {'range': rng, 'newText': ' '.join(parts)}, 'insertTextFormat': 2}

    def variable_items(self, path: str, m: MethodDef, off: int, prefix: str, rng: dict):
        ws = self.ws
        a = ws.analysis(path)
        p = prefix.lower()
        items: dict[str, dict] = {}

        def add(name, kind, detail, rank):
            if name in items or not name.lower().startswith(p):
                return
            items[name] = {'label': name, 'kind': kind, 'detail': detail,
                           'sortText': f'{rank}{name}', 'textEdit': {'range': rng, 'newText': name}}

        for s in sorted(a.scopes_at(off), key=lambda s: -s.start):
            for b in s.bindings.values():
                add(b.name, CI_VARIABLE, b.kind, 0)
        side = 'class' if m.class_side else 'instance'
        for name, (kind, owner) in ws.fields(m.class_name, side)[0].items():
            add(name, CI_FIELD, f'{kind} of {owner}', 1)
        for name in PSEUDO:
            add(name, CI_KEYWORD, 'pseudo-variable', 2)
        if prefix[:1].isupper() or not prefix:
            for name in ws.ws_classes:
                add(name, CI_CLASS, 'workspace class', 3)
            if prefix:
                for name in ws.class_names():
                    add(name, CI_CLASS, 'class', 4)
                    if len(items) > 400:
                        break
                for name in ws.image.globals:
                    add(name, CI_CONSTANT, 'global', 5)
        return {'isIncomplete': True, 'items': list(items.values())[:400]}

    # ------------------------------------------------------------------ code actions
    def on_textDocument_codeAction(self, params: dict):
        path = uri_to_path(params['textDocument']['uri'])
        if path not in self.ws.files:
            return None
        li = self.lines(path)
        s = li.offset(params['range']['start'])
        e = li.offset(params['range']['end'])
        a = self.ws.analysis(path)
        actions = []
        for d in a.diags:
            if d.end < s or d.start > e or not d.code:
                continue
            for title, edit, preferred in self.fixes(path, d):
                act = {'title': title, 'kind': 'quickfix', 'edit': edit}
                if preferred:
                    act['isPreferred'] = True
                actions.append(act)
        return actions

    def edit(self, path: str, start: int, end: int, text: str) -> dict:
        return {'changes': {path_to_uri(path): [{'range': self.lines(path).range(start, end),
                                                  'newText': text}]}}

    def fixes(self, path: str, d):
        text = self.ws.files[path].text
        data = d.data or {}
        if d.code == 'trailing-comma':
            yield 'Remove trailing comma', self.edit(path, d.start, d.end, ''), True
        elif d.code == 'missing-comma':
            yield 'Insert missing comma', self.edit(path, data['insert_at'], data['insert_at'], ','), True
        elif d.code == 'precedence':
            a, b = data['wrap']
            yield 'Add parentheses', {'changes': {path_to_uri(path): [
                {'range': self.lines(path).range(a, a), 'newText': '('},
                {'range': self.lines(path).range(b, b), 'newText': ')'}]}}, True
        elif d.code in ('undeclared', 'unknown-class', 'bool-class'):
            r = data.get('range')
            for i, sug in enumerate(data.get('suggest') or []):
                yield f"Change to '{sug}'", self.edit(path, r[0], r[1], sug), i == 0
            if d.code == 'undeclared' and data['name'][:1].islower():
                yield from self.declare_fixes(path, d)
        elif d.code in ('dnu', 'unknown-selector'):
            parts = data['parts']
            ins = data.get('insert')
            if ins:
                yield ins['title'], self.edit(path, ins['at'], ins['at'], ins['text']), True
            for i, cls in enumerate(data.get('suggest_class') or []):
                a, b = data['class_range']
                yield f'Change to {cls}', self.edit(path, a, b, cls), i == 0 and not ins
            if data.get('wrap'):
                a, b = data['wrap']
                yield 'Add parentheses', {'changes': {path_to_uri(path): [
                    {'range': self.lines(path).range(a, a), 'newText': '('},
                    {'range': self.lines(path).range(b, b), 'newText': ')'}]}}, False
            for i, sug in enumerate(data.get('suggest_selector') or []):
                kws = sug.split(':')[:-1] if ':' in sug else [sug]
                if len(kws) != len(parts):
                    continue
                edits = [{'range': self.lines(path).range(ps, pe),
                          'newText': kw + (':' if ':' in sug else '')}
                         for (ps, pe), kw in zip(parts, kws)]
                yield f'Change to #{sug}', {'changes': {path_to_uri(path): edits}}, i == 0
            if data.get('create'):
                fix = self.create_method_fix(data['create'])
                if fix is not None:
                    yield fix
        elif d.code in ('missing-colon', 'missing-period'):
            at = data['insert_at']
            yield data['title'], self.edit(path, at, at, data['text']), True
        elif d.code == 'unreachable':
            a, b = data['delete']
            yield 'Remove unreachable code', self.edit(path, a, b, data['text']), True
        elif d.code == 'unused-field' and data.get('delete'):
            a, b = data['delete']
            yield f"Remove unused variable '{data['name']}'", self.edit(path, a, b, data.get('text', '')), True
        elif d.code == 'unused-temp':
            yield f"Remove unused temporary '{data['name']}'", self.remove_temp(path, text, data), True
        elif d.code == 'class-var-case':
            new = data['rename_to']
            sf = self.ws.files[path]
            owner = sf.tonel.definition.name if sf.tonel.definition else None
            o = Occ(d.start, d.end, 'field', text[d.start:d.end], owner=owner)
            yield f"Rename class variable to '{new}'", self.rename_edit(path, o, new), True

    def create_method_fix(self, spec: dict):
        """'Create method' quick fix: a stub at the end of the class's file."""
        hit = self.ws.ws_classes.get(spec['class'])
        if hit is None or hit[1] not in self.ws.files:
            return None
        cpath = hit[1]
        text = self.ws.files[cpath].text
        label = spec['class'] + (' class' if spec['side'] == 'class' else '')
        stub = (("\n" if text.endswith('\n') else '\n\n')
                + "{\n\t#category : #'as yet unclassified'\n}\n"
                + f"{label} >> {spec['pattern']} [\n\n\tself shouldBeImplemented\n]\n")
        sel = ''.join(w for w in spec['pattern'].split()[::2]) if ':' in spec['pattern'] \
            else spec['pattern'].split()[0]
        return (f'Create method #{sel} in {label}',
                self.edit(cpath, len(text), len(text), stub), False)

    def declare_fixes(self, path: str, d):
        data = d.data
        name = data['name']
        sf = self.ws.files[path]
        text = sf.text
        m = next((m for m in sf.tonel.methods if m.body_open == data['method_open']), None)
        if m is not None and m.body is not None:
            if m.body.temps_span:
                close = m.body.temps_span[1] - 1
                ins = f'{name} ' if text[close - 1].isspace() else f' {name} '
                yield f"Declare '{name}' as temporary", self.edit(path, close, close, ins), False
            else:
                at = m.body_open + 1
                yield (f"Declare '{name}' as temporary",
                       self.edit(path, at, at, f'\n\t| {name} |'), False)
        hit = self.ws.ws_classes.get(data['class'])
        if hit is None:
            return
        cdef, cpath = hit
        key = 'instVars' if data['side'] == 'instance' else 'classInstVars'
        what = 'instance variable' if key == 'instVars' else 'class-instance variable'
        entry = cdef.entries.get(key)
        if entry is not None and entry.value.kind == 'list':
            items = entry.value.value
            if items:
                at = items[-1].end
                ins = f",\n\t\t'{name}'"
                yield (f"Declare '{name}' as {what} of {cdef.name}",
                       self.edit(cpath, at, at, ins), False)
            else:
                yield (f"Declare '{name}' as {what} of {cdef.name}",
                       self.edit(cpath, entry.value.start, entry.value.end, f"[\n\t\t'{name}'\n\t]"), False)
        else:
            anchor = cdef.entries.get('superclass') or cdef.entries.get('name')
            if anchor is None:
                return
            at = anchor.value.end
            ins = f",\n\t#{key} : [\n\t\t'{name}'\n\t]"
            yield (f"Declare '{name}' as {what} of {cdef.name}", self.edit(cpath, at, at, ins), False)

    def remove_temp(self, path: str, text: str, data: dict) -> dict:
        s, e = data['start'], data['end']
        left = text.rfind('|', 0, s)
        right = text.find('|', e)
        if left >= 0 and right >= 0 and text[left + 1:right].split() == [data['name']]:
            a, b = left, right + 1
            ls = text.rfind('\n', 0, a) + 1
            le = text.find('\n', b)
            le = len(text) if le < 0 else le
            if not text[ls:a].strip() and not text[b:le].strip():
                a, b = ls, min(le + 1, len(text))
            return self.edit(path, a, b, '')
        if e < len(text) and text[e] == ' ':
            return self.edit(path, s, e + 1, '')
        return self.edit(path, s - 1 if s > 0 and text[s - 1] == ' ' else s, e, '')

    # ------------------------------------------------------------------ rename
    def renamable(self, o: Occ | None) -> bool:
        if o is None:
            return False
        if o.kind == 'local':
            return True
        return o.kind == 'field' and o.owner in self.ws.ws_classes

    def on_textDocument_prepareRename(self, params: dict):
        hit = self.occ_at(params)
        if hit is None or not self.renamable(hit[2]):
            return None
        path, a, o = hit
        return {'range': self.lines(path).range(o.start, o.end), 'placeholder': o.name}

    def on_textDocument_rename(self, params: dict):
        hit = self.occ_at(params)
        new = params.get('newName', '')
        if hit is None or not self.renamable(hit[2]):
            raise ValueError('Only variables can be renamed')
        if not re.fullmatch(r'[A-Za-z_]\w*', new) or new in PSEUDO:
            raise ValueError(f'{new!r} is not a valid variable name')
        path, a, o = hit
        return self.rename_edit(path, o, new)

    def rename_edit(self, path: str, o: Occ, new: str) -> dict:
        changes: dict[str, list] = {}
        seen = set()
        for p, s, e in self.references(path, o, True):
            if (p, s) in seen:
                continue
            seen.add((p, s))
            changes.setdefault(path_to_uri(p), []).append(
                {'range': self.lines(p).range(s, e), 'newText': new})
        return {'changes': changes}


# ---------------------------------------------------------------------- CLI


def check(root: str) -> int:
    root = os.path.abspath(root)
    ws = Workspace(root, Image.load(IMAGE_DUMP))
    ws.scan_disk(set())
    if not ws.image.loaded:
        print(f'(no image dump at {IMAGE_DUMP}: image-aware checks are off)', file=sys.stderr)
    errors = 0
    for path in sorted(ws.files):
        text = ws.files[path].text
        for d in sorted(ws.analysis(path).diags, key=lambda d: d.start):
            line = text.count('\n', 0, d.start) + 1
            col = d.start - (text.rfind('\n', 0, d.start) + 1) + 1
            print(f'{os.path.relpath(path)}:{line}:{col}: {SEVERITY_NAME[d.severity]}: {d.message}')
            errors += d.severity == ERROR
    return 1 if errors else 0


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == '--version':
        print(VERSION)
        return
    if args and args[0] == '--check':
        sys.exit(check(args[1] if len(args) > 1 else '.'))
    if args and args[0] == '--format':
        from formatter import cli as format_cli
        sys.exit(format_cli(args[1:]))
    Server().serve()


if __name__ == '__main__':
    main()
