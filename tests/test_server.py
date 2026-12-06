"""End-to-end tests for the smalltalk-ls server core (sync, diagnostics, protocol).

    python3 -m unittest discover -s ~/.local/share/smalltalk-ls/tests
"""
from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

from lsp_client import LspClient, LspError, path_to_uri  # noqa: E402

A = """Class {
\t#name : #TstA,
\t#superclass : #Object,
\t#instVars : [
\t\t'count'
\t],
\t#category : #Tst
}

{ #category : #accessing }
TstA >> count [
\t^ count
]

{ #category : #accessing }
TstA >> increment [
\tcount := self count + 1
]
"""

B = """Class {
\t#name : #TstB,
\t#superclass : #Object,
\t#category : #Tst
}

{ #category : #running }
TstB >> run [
\t| a |
\ta := TstA new.
\ta increment.
\t^ TstA new frobnicate
]
"""

U = """Class {
\t#name : #TstU,
\t#superclass : #Object,
\t#category : #Tst
}

{ #category : #running }
TstU >> emoji [
\t^ '\U0001F600\U0001F600' , zork
]
"""

C = """Class {
\t#name : #TstC,
\t#superclass : #Object,
\t#category : #Tst
}

{ #category : #running }
TstC >> hello [
\t^ 42
]
"""

USES_C = """Class {
\t#name : #TstD,
\t#superclass : #Object,
\t#category : #Tst
}

{ #category : #running }
TstD >> make [
\t^ TstC new hello
]
"""


def has(diags, text):
    return any(text in d['message'] for d in diags)


def line_of(text, needle):
    return next(i for i, l in enumerate(text.split('\n')) if needle in l)


class Project:
    """A temporary Tonel project."""

    def __init__(self, files: dict[str, str]):
        self.root = tempfile.mkdtemp(prefix='stls-test-')
        os.mkdir(os.path.join(self.root, '.git'))
        self.src = os.path.join(self.root, 'src', 'Tst')
        os.makedirs(self.src)
        self.write('package.st', 'Package {\n\t#name : #Tst\n}\n')
        for name, text in files.items():
            self.write(name, text)

    def path(self, name: str) -> str:
        return os.path.join(self.src, name)

    def write(self, name: str, text: str) -> str:
        p = self.path(name)
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write(text)
        return p

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


class ServerTest(unittest.TestCase):
    files = {'TstA.class.st': A, 'TstB.class.st': B, 'TstU.class.st': U}
    env: dict = {}
    debounce = 0.05

    def setUp(self):
        self.proj = Project(self.files)
        self.c = LspClient(root=self.proj.root, env=self.env, debounce=self.debounce)
        self.addCleanup(self.proj.cleanup)
        self.addCleanup(self._stop)

    def _stop(self):
        if self.c.proc.poll() is None:
            try:
                self.c.shutdown(timeout=5)
            except Exception:
                self.c.kill()

    def uri(self, name):
        return path_to_uri(self.proj.path(name))

    def hover(self, uri, line, ch):
        return self.c.request('textDocument/hover', {'textDocument': {'uri': uri},
                                                     'position': {'line': line, 'character': ch}})

    def definition(self, uri, line, ch):
        r = self.c.request('textDocument/definition', {'textDocument': {'uri': uri},
                                                       'position': {'line': line, 'character': ch}})
        return r if isinstance(r, list) else [r] if r else []


class TestLifecycle(unittest.TestCase):
    def setUp(self):
        self.proj = Project({'TstA.class.st': A})
        self.addCleanup(self.proj.cleanup)

    def test_initialize_shutdown_exit(self):
        c = LspClient(root=self.proj.root, initialize=False)
        with self.assertRaises(LspError) as e:  # before initialize
            c.request('textDocument/hover', {'textDocument': {'uri': 'file:///x.st'},
                                             'position': {'line': 0, 'character': 0}})
        self.assertEqual(e.exception.code, -32002)
        caps = c.initialize()['capabilities']
        self.assertEqual(caps['textDocumentSync']['change'], 2)
        self.assertEqual(caps['positionEncoding'], 'utf-16')
        with self.assertRaises(LspError) as e:
            c.request('initialize', {'capabilities': {}})
        self.assertEqual(e.exception.code, -32600)
        with self.assertRaises(LspError) as e:
            c.request('no/such/method', {})
        self.assertEqual(e.exception.code, -32601)
        c.request('shutdown')
        with self.assertRaises(LspError) as e:  # after shutdown
            c.request('textDocument/hover', {})
        self.assertEqual(e.exception.code, -32600)
        c.notify('exit')
        self.assertEqual(c.wait(10), 0)

    def test_exit_without_shutdown(self):
        c = LspClient(root=self.proj.root)
        c.notify('exit')
        self.assertEqual(c.wait(10), 1)

    def test_eof_exits(self):
        c = LspClient(root=self.proj.root)
        c.proc.stdin.close()
        self.assertEqual(c.wait(10), 1)

    def test_utf32_negotiation(self):
        c = LspClient(root=self.proj.root, capabilities={
            'general': {'positionEncodings': ['utf-8', 'utf-16', 'utf-32']}}, initialize=False)
        self.assertEqual(c.initialize()['capabilities']['positionEncoding'], 'utf-32')
        self.assertEqual(c.shutdown(), 0)

    def test_garbage_does_not_kill_server(self):
        c = LspClient(root=self.proj.root)
        c.proc.stdin.write(b'Content-Length: 5\r\n\r\n{bad}')
        c.proc.stdin.write(b'Content-Length: xyz\r\n\r\n')
        c.proc.stdin.flush()
        c.notify('textDocument/didOpen', {'textDocument': {'uri': 'untitled:Untitled-1',
                                                           'languageId': 'st', 'version': 1,
                                                           'text': 'Object >> foo [ ^ zork ]'}})
        self.assertIsNone(c.request('textDocument/hover', {
            'textDocument': {'uri': 'untitled:Untitled-1'}, 'position': {'line': 0, 'character': 18}}))
        self.assertEqual(c.shutdown(), 0)

    def test_cancel_request(self):
        c = LspClient(root=self.proj.root)
        # cancel a request that is still queued: the server answers RequestCancelled
        nxt = c._next_id + 1
        c.notify('$/cancelRequest', {'id': nxt})
        mid = c.send_request('textDocument/hover', {'textDocument': {'uri': path_to_uri(
            self.proj.path('TstA.class.st'))}, 'position': {'line': 11, 'character': 3}})
        self.assertEqual(mid, nxt)
        with self.assertRaises(LspError) as e:
            c.response(mid)
        self.assertEqual(e.exception.code, -32800)
        self.assertEqual(c.shutdown(), 0)


class TestSync(ServerTest):
    def test_open_and_incremental_utf16(self):
        uri = self.c.open(self.proj.path('TstU.class.st'))
        line = line_of(U, 'zork')
        d = [x for x in self.c.wait_for_diagnostics(uri, after=0, predicate=lambda d: has(d, 'zork'))
             if 'zork' in x['message']][0]
        # tab ^ space ' (2 surrogate pairs = 4 units) ' space , space -> 12
        self.assertEqual(d['range']['start'], {'line': line, 'character': 12})
        self.c.mark()
        self.c.change(uri, [{'range': self.c.range(line, 12, line, 16), 'text': 'zorkx'}])
        diags = self.c.wait_for_diagnostics(uri, predicate=lambda d: has(d, 'zorkx'))
        d = [x for x in diags if 'zorkx' in x['message']][0]
        self.assertEqual(d['range'], self.c.range(line, 12, line, 17))
        # insert between the two emoji (UTF-16 column 6), then a multi-line edit
        self.c.mark()
        self.c.change(uri, [{'range': self.c.range(line, 6, line, 6), 'text': 'é'},
                            {'range': self.c.range(line, 0, line, 0), 'text': '\tself yourself.\n'}])
        diags = self.c.wait_for_diagnostics(
            uri, predicate=lambda d: any(x['range']['start'] == {'line': line + 1, 'character': 13}
                                         and 'zorkx' in x['message'] for x in d))
        h = self.hover(uri, line + 1, 14)
        self.assertIn('zorkx', h['contents']['value'])
        # a full-text change (no range) is still accepted
        self.c.mark()
        self.c.change(uri, [{'text': U.replace('zork', 'zap')}])
        self.c.wait_for_diagnostics(uri, predicate=lambda d: has(d, 'zap') and not has(d, 'zork'))

    def test_utf32_positions(self):
        self.c.shutdown()
        self.c = LspClient(root=self.proj.root, debounce=0.05, capabilities={
            'general': {'positionEncodings': ['utf-32', 'utf-16']}})
        uri = self.c.open(self.proj.path('TstU.class.st'))
        line = line_of(U, 'zork')
        diags = self.c.wait_for_diagnostics(uri, after=0, predicate=lambda d: has(d, 'zork'))
        d = [x for x in diags if 'zork' in x['message']][0]
        self.assertEqual(d['range']['start'], {'line': line, 'character': 10})
        self.c.mark()
        self.c.change(uri, [{'range': self.c.range(line, 10, line, 14), 'text': 'zorkx'}])
        self.c.wait_for_diagnostics(uri, predicate=lambda d: has(d, 'zorkx'))

    def test_diagnostics_follow_edits(self):
        uri = self.c.open(self.proj.path('TstA.class.st'))
        self.c.wait_for_diagnostics(uri, after=0)
        line = line_of(A, 'count := self count + 1')
        self.c.mark()
        self.c.change(uri, [{'range': self.c.range(line, 1, line, 6), 'text': 'cuont'}])
        self.c.wait_for_diagnostics(uri, predicate=lambda d: has(d, "'cuont'"))
        self.c.mark()
        self.c.change(uri, [{'range': self.c.range(line, 1, line, 6), 'text': 'count'}])
        self.c.wait_for_diagnostics(uri, predicate=lambda d: not has(d, "'cuont'"))

    def test_hover_and_definition_after_shifting_edits(self):
        a_uri = self.c.open(self.proj.path('TstA.class.st'))
        b_uri = self.c.open(self.proj.path('TstB.class.st'))
        inc_line = line_of(A, 'TstA >> increment')
        b_line = line_of(B, 'a increment')
        locs = self.definition(b_uri, b_line, 4)
        self.assertEqual([l['range']['start']['line'] for l in locs if l['uri'] == a_uri], [inc_line])
        # shift TstA's methods down by 3 lines (unsaved, interface unchanged)
        body_line = line_of(A, '^ count')
        self.c.change(a_uri, [{'range': self.c.range(body_line, 0, body_line, 0),
                               'text': '\t"one"\n\t"two"\n\t"three"\n'}])
        locs = self.definition(b_uri, b_line, 4)
        self.assertEqual([l['range']['start']['line'] for l in locs if l['uri'] == a_uri], [inc_line + 3])
        h = self.hover(a_uri, body_line + 3, 4)  # `count` in `^ count`
        self.assertIn('count', h['contents']['value'])
        self.assertEqual(h['range']['start']['line'], body_line + 3)
        h = self.hover(b_uri, b_line, 4)
        self.assertIn('increment', h['contents']['value'])
        # go to definition of a selector from within the shifted file itself
        line = line_of(A, 'count := self count + 1') + 3
        locs = self.definition(a_uri, line, 16)
        self.assertEqual([l['range']['start']['line'] for l in locs], [line_of(A, 'TstA >> count')])

    def test_cross_file_method_added(self):
        a_uri = self.c.open(self.proj.path('TstA.class.st'))
        b_uri = self.uri('TstB.class.st')  # not open: diagnostics come from the workspace scan
        self.c.wait_for_diagnostics(b_uri, after=0, predicate=lambda d: has(d, 'frobnicate'))
        self.c.mark()
        end = len(A.split('\n')) - 1
        self.c.change(a_uri, [{'range': self.c.range(end, 0, end, 0),
                               'text': '\n{ #category : #x }\nTstA >> frobnicate [\n\t^ 1\n]\n'}])
        self.c.wait_for_diagnostics(b_uri, predicate=lambda d: not has(d, 'frobnicate'))
        # undo: the warning comes back
        self.c.mark()
        self.c.change(a_uri, [{'text': A}])
        self.c.wait_for_diagnostics(b_uri, predicate=lambda d: has(d, 'frobnicate'))

    def test_close_reverts_to_disk(self):
        a_uri = self.c.open(self.proj.path('TstA.class.st'))
        b_uri = self.uri('TstB.class.st')
        self.c.wait_for_diagnostics(b_uri, after=0, predicate=lambda d: has(d, 'frobnicate'))
        end = len(A.split('\n')) - 1
        self.c.mark()
        self.c.change(a_uri, [{'range': self.c.range(end, 0, end, 0),
                               'text': '\nTstA >> frobnicate [\n\t^ 1\n]\n'}])
        self.c.wait_for_diagnostics(b_uri, predicate=lambda d: not has(d, 'frobnicate'))
        self.c.mark()
        self.c.close_doc(a_uri)  # unsaved edits are dropped: back to what is on disk
        self.c.wait_for_diagnostics(b_uri, predicate=lambda d: has(d, 'frobnicate'))

    def test_document_outside_root(self):
        other = tempfile.mkdtemp(prefix='stls-outside-')
        self.addCleanup(shutil.rmtree, other, True)
        p = os.path.join(other, 'TstU.class.st')
        with open(p, 'w') as fh:
            fh.write(U.replace('TstU', 'TstOut'))
        uri = self.c.open(p)
        self.c.wait_for_diagnostics(uri, after=0, predicate=lambda d: has(d, 'zork'))
        self.c.mark()
        self.c.close_doc(uri)
        self.c.wait_for_diagnostics(uri, predicate=lambda d: d == [])


class TestDisk(ServerTest):
    env = {'SMALLTALK_LS_POLL': '0.2'}

    def test_file_created_and_deleted(self):
        d_uri = self.uri('TstD.class.st')
        self.proj.write('TstD.class.st', USES_C)
        self.c.wait_for_diagnostics(d_uri, after=0, predicate=lambda d: has(d, 'TstC'))
        self.c.mark()
        c_path = self.proj.write('TstC.class.st', C)
        self.c.wait_for_diagnostics(d_uri, predicate=lambda d: not has(d, 'TstC'))
        self.c.mark()
        os.unlink(c_path)
        self.c.wait_for_diagnostics(d_uri, predicate=lambda d: has(d, 'TstC'))
        # a deleted file's own diagnostics are cleared
        self.c.mark()
        os.unlink(self.proj.path('TstU.class.st'))
        self.c.wait_for_diagnostics(self.uri('TstU.class.st'), predicate=lambda d: d == [])

    def test_open_buffer_wins_over_disk(self):
        uri = self.c.open(self.proj.path('TstU.class.st'))
        self.c.wait_for_diagnostics(uri, after=0, predicate=lambda d: has(d, 'zork'))
        self.c.mark()
        self.proj.write('TstU.class.st', U.replace('zork', 'diskonly'))
        time.sleep(0.8)  # several polls
        self.assertFalse(has(self.c.diagnostics[uri], 'diskonly'))
        self.assertTrue(has(self.c.diagnostics[uri], 'zork'))

    def test_file_deleted_while_open(self):
        uri = self.c.open(self.proj.path('TstU.class.st'))
        self.c.wait_for_diagnostics(uri, after=0, predicate=lambda d: has(d, 'zork'))
        os.unlink(self.proj.path('TstU.class.st'))
        time.sleep(0.6)
        h = self.hover(uri, line_of(U, 'zork'), 13)  # still served from the buffer
        self.assertIn('zork', h['contents']['value'])
        self.c.mark()
        self.c.close_doc(uri)
        self.c.wait_for_diagnostics(uri, predicate=lambda d: d == [])


class TestWatchedFiles(ServerTest):
    env = {'SMALLTALK_LS_POLL': '1000'}  # polling must not be what finds the change

    def setUp(self):
        self.proj = Project(self.files)
        self.addCleanup(self.proj.cleanup)
        caps = {'general': {'positionEncodings': ['utf-16']},
                'workspace': {'didChangeWatchedFiles': {'dynamicRegistration': True}}}
        self.c = LspClient(root=self.proj.root, env=self.env, debounce=0.05, capabilities=caps)
        self.addCleanup(self._stop)

    def test_registration_and_events(self):
        end = time.monotonic() + 10
        while not self.c.server_requests and time.monotonic() < end:
            time.sleep(0.02)
        reg = self.c.server_requests[0]
        self.assertEqual(reg['method'], 'client/registerCapability')
        self.assertEqual(reg['params']['registrations'][0]['method'], 'workspace/didChangeWatchedFiles')
        d_path = self.proj.write('TstD.class.st', USES_C)
        self.c.notify('workspace/didChangeWatchedFiles', {'changes': [{'uri': path_to_uri(d_path), 'type': 1}]})
        d_uri = path_to_uri(d_path)
        self.c.wait_for_diagnostics(d_uri, after=0, predicate=lambda d: has(d, 'TstC'))
        self.c.mark()
        c_path = self.proj.write('TstC.class.st', C)
        self.c.notify('workspace/didChangeWatchedFiles', {'changes': [{'uri': path_to_uri(c_path), 'type': 1}]})
        self.c.wait_for_diagnostics(d_uri, predicate=lambda d: not has(d, 'TstC'))
        self.c.mark()
        os.unlink(c_path)
        self.c.notify('workspace/didChangeWatchedFiles', {'changes': [{'uri': path_to_uri(c_path), 'type': 3}]})
        self.c.wait_for_diagnostics(d_uri, predicate=lambda d: has(d, 'TstC'))


HIER = {
    'Base.class.st': """Class {
\t#name : #Base,
\t#superclass : #Object,
\t#instVars : [
\t\t'shared',
\t\t'typed'
\t],
\t#category : #Tst
}

{ #category : #init }
Base >> init [
\ttyped := OrderedCollection new
]
""",
    'Sub.class.st': """Class {
\t#name : #Sub,
\t#superclass : #Base,
\t#category : #Tst
}

{ #category : #x }
Sub >> useShared [
\t^ shared
]

{ #category : #x }
Sub >> setTyped [
\ttyped := OrderedCollection new
]

{ #category : #x }
Sub >> foo [
\t^ typed addFirst: 3
]
""",
    'Fac.class.st': """Class {
\t#name : #Fac,
\t#superclass : #Object,
\t#category : #Tst
}

{ #category : #x }
Fac class >> new [
\t^ super new
]

{ #category : #x }
Fac >> bar [
\t^ 1
]
""",
    'Other.class.st': """Class {
\t#name : #Other,
\t#superclass : #Object,
\t#category : #Tst
}

{ #category : #x }
Other >> make [
\t^ Fac new baz
]
""",
}

# (file, old, new, body_only): edits whose effect on *other* files' diagnostics the
# incremental workspace must notice; body-only ones must not re-check everything
HIER_EDITS = [
    ('Sub.class.st', '^ shared', '^ 1', True),
    ('Sub.class.st', 'typed := OrderedCollection new', 'typed := Set new', True),
    ('Fac.class.st', '^ super new', '^ 3', True),
    ('Sub.class.st', '^ 1', '^ self instVarNamed: #shared', False),
    ('Sub.class.st', 'typed := Set new', 'typed := OrderedCollection new', False),
    ('Fac.class.st', '^ 3', '^ self basicNew', True),
    ('Sub.class.st', '^ self instVarNamed: #shared', '^ shared', False),
]


def snapshot(w):
    return {p: sorted((d.start, d.end, d.severity, d.message) for d in w.analysis(p).diags)
            for p in sorted(w.files)}


def fresh_copy(ws):
    from analysis import Workspace
    fresh = Workspace(ws.root, ws.image)
    with fresh.batch():
        for q in ws.files:
            fresh.set_text(q, ws.files[q].text)
    return fresh


class TestIncrementalIndex(unittest.TestCase):
    """Body/interface edits: incremental results must equal a fresh workspace's."""
    REAL = '/home/joschi/git/swa2026-27-group19/src'

    def test_cross_file_body_dependencies(self):
        from analysis import Image, Workspace
        from server import IMAGE_DUMP
        proj = Project(HIER)
        self.addCleanup(proj.cleanup)
        ws = Workspace(proj.root, Image.load(IMAGE_DUMP))
        ws.scan_disk(set())
        snapshot(ws)
        for name, old, new, body_only in HIER_EDITS:
            p = proj.path(name)
            text = ws.files[p].text
            self.assertIn(old, text)
            gen = ws.gen
            ws.set_text(p, text.replace(old, new, 1))
            if body_only:
                self.assertEqual(ws.gen, gen, 'a body edit must not re-check everything')
            self.assertEqual(snapshot(ws), snapshot(fresh_copy(ws)), f'after {old!r} -> {new!r}')

    def test_incremental_equals_fresh(self):
        from analysis import Image, Workspace
        from server import IMAGE_DUMP
        if not os.path.isdir(self.REAL):
            self.skipTest('project not available')
        root = tempfile.mkdtemp(prefix='stls-inc-')
        self.addCleanup(shutil.rmtree, root, True)
        shutil.copytree(self.REAL, os.path.join(root, 'src'), ignore=shutil.ignore_patterns('images'))
        image = Image.load(IMAGE_DUMP)
        ws = Workspace(root, image)
        ws.scan_disk(set())
        paths = sorted(ws.files)
        for p in paths:
            ws.analysis(p)
        rnd = random.Random(1234)

        def body_ranges(sf):
            return [(m.body_open + 1, m.body_end - 1) for m in sf.tonel.methods if m.body_end - m.body_open > 2]

        for step in range(60):
            p = rnd.choice(paths)
            sf = ws.files[p]
            text = sf.text
            spans = body_ranges(sf)
            if not spans:
                continue
            s, e = rnd.choice(spans)
            kind = rnd.random()
            if kind < 0.4:  # delete a slice of a method body
                a = rnd.randint(s, e)
                b = min(e, a + rnd.randint(1, 30))
                new = text[:a] + text[b:]
            elif kind < 0.8:  # insert an identifier / expression
                a = rnd.randint(s, e)
                ins = rnd.choice([' foo ', '. x := 3', ' self ', "'str'", ' movementVector ',
                                  ' resourceManager := ResourceManager new. ', '[', ']', '^ 1.',
                                  ' instVarNamed: #form put: 3. '])
                new = text[:a] + ins + text[a:]
            elif kind < 0.9:  # replace a whole method body
                new = text[:s] + '\n\t^ self\n' + text[e:]
            elif kind < 0.95:  # add a method (interface change)
                new = text.rstrip('\n') + f'\n\n{{ #category : #x }}\n' \
                    f'{sf.tonel.methods[0].class_name} >> added{step} [\n\t^ self\n]\n'
            else:
                new = text  # no-op
            ws.set_text(p, new)
            for q in rnd.sample(paths, 5):  # analyses are computed lazily, in any order
                ws.analysis(q)
            if step % 4 == 3:
                self.assertEqual(snapshot(ws), snapshot(fresh_copy(ws)), f'step {step}')
                # hover/definition data must point at the current MethodDefs
                for sel, impls in ws.implementors.items():
                    for m, q in impls:
                        self.assertIn(m, ws.files[q].tonel.methods)
                for name, (d, q) in ws.ws_classes.items():
                    self.assertIs(d, ws.files[q].tonel.definition)


if __name__ == '__main__':
    unittest.main()
