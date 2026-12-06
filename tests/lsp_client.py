"""Tiny LSP test client: runs smalltalk-ls (server.py) as a subprocess over stdio.

Pure standard library. Typical use:

    from lsp_client import LspClient, path_to_uri

    with LspClient(root='/path/to/project') as c:      # starts server, initialize + initialized
        uri = c.open('/path/to/project/src/Foo.class.st')   # didOpen (text read from disk)
        diags = c.wait_for_diagnostics(uri)            # next publishDiagnostics for uri
        c.change(uri, [{'range': c.range(3, 0, 3, 5), 'text': 'bar'}])   # incremental didChange
        hover = c.request('textDocument/hover', {'textDocument': {'uri': uri},
                                                 'position': {'line': 3, 'character': 1}})
    # leaving the block sends shutdown + exit and waits for the process

API (all methods are synchronous, `timeout` in seconds):

    LspClient(root=None, server=SERVER, env=None, capabilities=None, initialize=True,
              init_options=None, debounce=None)
        root          project directory (sent as rootUri and workspaceFolders); None = no root
        capabilities  ClientCapabilities dict; default: utf-16 only, no dynamic registration
        initialize    False: only start the process (call .initialize(...) yourself)
        debounce      sets SMALLTALK_LS_DEBOUNCE (seconds) for the server process
    c.initialize(root=None, capabilities=None) -> InitializeResult (also sends `initialized`)
    c.request(method, params=None, timeout=10) -> result; raises LspError(code, message)
    c.send_request(method, params=None) -> id    (no waiting; see c.response(id))
    c.response(id, timeout=10) -> result         raises LspError
    c.notify(method, params=None)
    c.open(path, text=None, version=1) -> uri    textDocument/didOpen (text defaults to file contents)
    c.change(uri, changes, version=None)         didChange; `changes` is a list of
                                                 {'range': ..., 'text': ...} or {'text': full}
    c.close_doc(uri)                             didClose
    c.range(l1, c1, l2, c2) -> LSP Range dict
    c.wait_for_diagnostics(uri, timeout=10, predicate=None, after=None) -> list
        waits for a publishDiagnostics for `uri` that arrives after the last call to
        c.mark() (or `after`, a sequence number) and satisfies predicate(diags)
    c.mark() -> sequence number of the newest received message
    c.diagnostics       dict uri -> latest published diagnostics
    c.notifications     list of (seq, method, params) received from the server
    c.server_requests   list of requests the server sent us (auto-answered with `null`,
                        or with c.request_handlers[method](params) if registered)
    c.shutdown(timeout=10) -> exit code          shutdown request + exit notification
    c.wait(timeout=10) -> exit code              wait for the process to end (closes pipes)
    c.kill()

Helpers: path_to_uri(path), uri_to_path(uri), LspError.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from urllib.parse import quote, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(os.path.dirname(HERE), 'server.py')

DEFAULT_CAPS = {
    'general': {'positionEncodings': ['utf-16']},
    'textDocument': {'completion': {'completionItem': {'snippetSupport': True}},
                     'publishDiagnostics': {'versionSupport': True}},
    'workspace': {'didChangeWatchedFiles': {'dynamicRegistration': False}},
}


def path_to_uri(path: str) -> str:
    return 'file://' + quote(os.path.abspath(path))


def uri_to_path(uri: str) -> str:
    return unquote(urlparse(uri).path)


class LspError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f'{code}: {message}')
        self.code = code
        self.message = message


class LspClient:
    def __init__(self, root: str | None = None, server: str = SERVER, env: dict | None = None,
                 capabilities: dict | None = None, initialize: bool = True,
                 init_options=None, debounce: float | None = None):
        e = dict(os.environ)
        e.update(env or {})
        if debounce is not None:
            e['SMALLTALK_LS_DEBOUNCE'] = str(debounce)
        self.proc = subprocess.Popen([sys.executable, server], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e)
        self.root = root
        self.capabilities = capabilities if capabilities is not None else DEFAULT_CAPS
        self.init_options = init_options
        self.diagnostics: dict[str, list] = {}
        self.notifications: list[tuple[int, str, object]] = []
        self.server_requests: list[dict] = []
        self.request_handlers: dict = {}
        self.versions: dict[str, int] = {}
        self.stderr: list[str] = []
        self._responses: dict = {}
        self._seq = 0
        self._mark = 0
        self._next_id = 0
        self._cv = threading.Condition()
        self._wlock = threading.Lock()
        self._closed = False
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        self.init_result = self.initialize(root) if initialize else None

    # ------------------------------------------------------------------ context manager
    def __enter__(self) -> 'LspClient':
        return self

    def __exit__(self, *exc) -> None:
        if self.proc.poll() is None:
            try:
                self.shutdown(timeout=5)
            except Exception:
                self.kill()

    # ------------------------------------------------------------------ wire
    def _write(self, msg: dict) -> None:
        body = json.dumps(msg).encode('utf-8')
        with self._wlock:
            self.proc.stdin.write(b'Content-Length: %d\r\n\r\n' % len(body) + body)
            self.proc.stdin.flush()

    def _read(self) -> None:
        try:
            self._read_loop()
        except (ValueError, OSError):  # pipe closed under us
            pass
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def _read_loop(self) -> None:
        out = self.proc.stdout
        while True:
            length = None
            while True:
                line = out.readline()
                if not line:
                    with self._cv:
                        self._closed = True
                        self._cv.notify_all()
                    return
                line = line.strip()
                if not line:
                    break
                k, _, v = line.partition(b':')
                if k.strip().lower() == b'content-length':
                    length = int(v)
            if length is None:
                continue
            msg = json.loads(out.read(length))
            if 'method' in msg and 'id' in msg:
                self._answer(msg)
                continue
            with self._cv:
                self._seq += 1
                if 'method' in msg:
                    params = msg.get('params')
                    self.notifications.append((self._seq, msg['method'], params))
                    if msg['method'] == 'textDocument/publishDiagnostics':
                        self.diagnostics[params['uri']] = params['diagnostics']
                else:
                    self._responses[msg.get('id')] = msg
                self._cv.notify_all()

    def _read_err(self) -> None:
        try:
            for line in self.proc.stderr:
                self.stderr.append(line.decode('utf-8', 'replace'))
        except (ValueError, OSError):
            pass

    def _answer(self, msg: dict) -> None:
        with self._cv:
            self.server_requests.append(msg)
            self._cv.notify_all()
        handler = self.request_handlers.get(msg['method'])
        result = handler(msg.get('params')) if handler else None
        self._write({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})

    # ------------------------------------------------------------------ messages
    def send_request(self, method: str, params=None) -> int:
        with self._cv:
            self._next_id += 1
            mid = self._next_id
        self._write({'jsonrpc': '2.0', 'id': mid, 'method': method, 'params': params})
        return mid

    def response(self, mid: int, timeout: float = 10):
        end = time.monotonic() + timeout
        with self._cv:
            while mid not in self._responses:
                left = end - time.monotonic()
                if left <= 0 or self._closed:
                    raise TimeoutError(f'no response to request {mid}')
                self._cv.wait(left)
            msg = self._responses.pop(mid)
        if 'error' in msg:
            raise LspError(msg['error'].get('code'), msg['error'].get('message', ''))
        return msg.get('result')

    def request(self, method: str, params=None, timeout: float = 10):
        return self.response(self.send_request(method, params), timeout)

    def notify(self, method: str, params=None) -> None:
        self._write({'jsonrpc': '2.0', 'method': method, 'params': params})

    def mark(self) -> int:
        with self._cv:
            self._mark = self._seq
            return self._seq

    def wait_for(self, method: str, timeout: float = 10, predicate=None, after: int | None = None):
        """Wait for a notification `method` (newer than mark()/after) with predicate(params)."""
        after = self._mark if after is None else after
        end = time.monotonic() + timeout
        with self._cv:
            while True:
                for seq, m, params in self.notifications:
                    if seq > after and m == method and (predicate is None or predicate(params)):
                        return params
                left = end - time.monotonic()
                if left <= 0 or self._closed:
                    raise TimeoutError(f'no {method} notification')
                self._cv.wait(left)

    def wait_for_diagnostics(self, uri: str, timeout: float = 10, predicate=None,
                             after: int | None = None) -> list:
        params = self.wait_for('textDocument/publishDiagnostics', timeout,
                               lambda p: p['uri'] == uri and (predicate is None or predicate(p['diagnostics'])),
                               after)
        return params['diagnostics']

    # ------------------------------------------------------------------ lifecycle
    def initialize(self, root: str | None = None, capabilities: dict | None = None):
        root = root if root is not None else self.root
        params = {'processId': os.getpid(), 'capabilities': capabilities or self.capabilities,
                  'rootUri': path_to_uri(root) if root else None,
                  'workspaceFolders': [{'uri': path_to_uri(root), 'name': os.path.basename(root)}]
                  if root else None}
        if self.init_options is not None:
            params['initializationOptions'] = self.init_options
        result = self.request('initialize', params, timeout=60)
        self.notify('initialized', {})
        return result

    def shutdown(self, timeout: float = 10) -> int:
        self.request('shutdown', None, timeout)
        self.notify('exit', None)
        return self.wait(timeout)

    def wait(self, timeout: float = 10) -> int:
        """Wait for the server process to end; returns its exit code."""
        code = self.proc.wait(timeout)
        self._close_pipes()
        return code

    def kill(self) -> None:
        self.proc.kill()
        self.wait()

    def _close_pipes(self) -> None:
        for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                f.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ documents
    def open(self, path: str, text: str | None = None, version: int = 1) -> str:
        if text is None:
            with open(path, encoding='utf-8') as fh:
                text = fh.read()
        uri = path_to_uri(path) if '://' not in path else path
        self.versions[uri] = version
        self.notify('textDocument/didOpen', {'textDocument': {
            'uri': uri, 'languageId': 'st', 'version': version, 'text': text}})
        return uri

    def change(self, uri: str, changes: list, version: int | None = None) -> int:
        version = version if version is not None else self.versions.get(uri, 0) + 1
        self.versions[uri] = version
        self.notify('textDocument/didChange', {'textDocument': {'uri': uri, 'version': version},
                                               'contentChanges': changes})
        return version

    def close_doc(self, uri: str) -> None:
        self.notify('textDocument/didClose', {'textDocument': {'uri': uri}})

    @staticmethod
    def range(l1: int, c1: int, l2: int, c2: int) -> dict:
        return {'start': {'line': l1, 'character': c1}, 'end': {'line': l2, 'character': c2}}
