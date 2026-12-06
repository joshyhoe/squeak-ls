"""Tests for features.py (semantic tokens, folding, signature help, hierarchies, ...).

    python3 -m unittest discover -s ~/.local/share/smalltalk-ls/tests
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import server  # noqa: E402
from features import TOKEN_MODIFIERS, TOKEN_TYPES, fuzzy_score  # noqa: E402

PROJECT = '/home/joschi/git/swa2026-27-group19'

ANIMAL = '''"
An animal.
Second line.
"
Class {
\t#name : #Animal,
\t#superclass : #Object,
\t#instVars : [
\t\t'name'
\t],
\t#classVars : [
\t\t'Count'
\t],
\t#category : #Zoo
}

{ #category : #accessing }
Animal >> name [
\t^ name
]

{
\t#category : #accessing,
\t#'squeak_changestamp' : 'x 1/1/2026 10:00'
}
Animal >> name: aString age: anInteger [
\t"set the
\tname"
\t| t |
\tt := aString , 'x'.
\tname := t.
\t#(1 2) do: [ :each |
\t\tTranscript show: each printString ].
\t^ self
]

{ #category : #sounds }
Animal >> speak [
\t^ self subclassResponsibility
]

{ #category : #misc }
Animal class >> named: aString [
\t<primitive: 60>
\t^ self new name: aString age: 3; yourself
]
'''

DOG = '''Class {
\t#name : #Dog,
\t#superclass : #Animal,
\t#category : #Zoo
}

{ #category : #sounds }
Dog >> speak [
\t^ '\U0001F600' , name
]

{ #category : #sounds }
Dog >> bark [
\tself speak.
\tself name: 'x' age: (1 + 2).
\t^ Dog named: 'rex'
]
'''

PACKAGE = "Package { #name : #Zoo }\n"


class FeaturesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='stls-features-')
        os.makedirs(os.path.join(cls.tmp, 'src', 'Zoo'))
        open(os.path.join(cls.tmp, '.git-s-metadata'), 'w').close()
        cls.paths = {}
        for name, text in (('Animal', ANIMAL), ('Dog', DOG)):
            p = os.path.join(cls.tmp, 'src', 'Zoo', f'{name}.class.st')
            with open(p, 'w', encoding='utf-8') as fh:
                fh.write(text)
            cls.paths[name] = p
        with open(os.path.join(cls.tmp, 'src', 'Zoo', 'package.st'), 'w') as fh:
            fh.write(PACKAGE)
        s = server.Server()
        s.send = lambda msg: None
        cls.caps = s.on_initialize({'rootUri': server.path_to_uri(cls.tmp), 'capabilities': {
            'general': {'positionEncodings': ['utf-16']}}})['capabilities']
        s.on_initialized({})
        cls.s = s

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------------------
    def td(self, name):
        return {'uri': server.path_to_uri(self.paths[name])}

    def pos(self, name, needle, delta=0, nth=0):
        text = self.s.ws.files[self.paths[name]].text
        i = -1
        for _ in range(nth + 1):
            i = text.index(needle, i + 1)
        return self.s.lines(self.paths[name]).pos(i + delta)

    def at(self, name, needle, delta=0, nth=0):
        return {'textDocument': self.td(name), 'position': self.pos(name, needle, delta, nth)}

    def tokens(self, name):
        data = self.s.on_textDocument_semanticTokens_full({'textDocument': self.td(name)})['data']
        lines = self.s.ws.files[self.paths[name]].text.split('\n')
        out = []
        line = col = 0
        for i in range(0, len(data), 5):
            dl, dc, ln, t, m = data[i:i + 5]
            self.assertGreaterEqual(dl, 0)
            line += dl
            col = col + dc if dl == 0 else dc
            # convert UTF-16 columns back to str indices for the check
            s16 = lines[line].encode('utf-16-le')
            word = s16[2 * col:2 * (col + ln)].decode('utf-16-le')
            mods = {TOKEN_MODIFIERS[b] for b in range(len(TOKEN_MODIFIERS)) if m >> b & 1}
            out.append((line, word, TOKEN_TYPES[t], mods))
        return out

    def find_tok(self, toks, word, nth=0):
        hits = [t for t in toks if t[1] == word]
        self.assertTrue(len(hits) > nth, f'{word!r} not among tokens')
        return hits[nth]

    # -- capabilities -------------------------------------------------------------------
    def test_capabilities(self):
        c = self.caps
        self.assertEqual(c['semanticTokensProvider']['legend']['tokenTypes'], TOKEN_TYPES)
        for k in ('foldingRangeProvider', 'signatureHelpProvider', 'implementationProvider',
                  'typeHierarchyProvider', 'callHierarchyProvider', 'selectionRangeProvider',
                  'codeLensProvider', 'workspaceSymbolProvider', 'hoverProvider'):
            self.assertIn(k, c)
        self.assertIn(':', c['signatureHelpProvider']['triggerCharacters'])

    # -- semantic tokens -----------------------------------------------------------------
    def test_semantic_tokens_kinds(self):
        toks = self.tokens('Animal')
        self.assertEqual(self.find_tok(toks, 'Class')[2], 'keyword')
        self.assertEqual(self.find_tok(toks, '#name')[2], 'decorator')
        self.assertEqual(self.find_tok(toks, '#category', 1)[2], 'decorator')  # method metadata
        self.assertEqual(self.find_tok(toks, '#Animal')[2:], ('class', {'declaration'}))
        name_decl = self.find_tok(toks, 'name')
        self.assertEqual(name_decl[2:], ('property', {'declaration'}))
        self.assertEqual(self.find_tok(toks, 'Count')[2:], ('property', {'declaration', 'static'}))
        self.assertEqual(self.find_tok(toks, 'aString')[2:], ('parameter', {'declaration', 'readonly'}))
        self.assertEqual(self.find_tok(toks, 'aString', 1)[2:], ('parameter', {'readonly'}))
        self.assertEqual(self.find_tok(toks, 't')[2:], ('variable', {'declaration'}))
        self.assertEqual(self.find_tok(toks, 'each')[2:], ('parameter', {'declaration', 'readonly'}))
        self.assertEqual(self.find_tok(toks, 'self')[2], 'keyword')
        self.assertEqual(self.find_tok(toks, 'speak')[2:], ('method', {'declaration'}))
        self.assertEqual(self.find_tok(toks, ',')[2], 'operator')
        self.assertEqual(self.find_tok(toks, 'named:')[2:], ('method', {'declaration', 'static'}))
        self.assertEqual(self.find_tok(toks, 'class')[2], 'keyword')  # Animal class >> named:
        self.assertEqual(self.find_tok(toks, 'primitive:')[2], 'decorator')
        # `name:` send inside named: resolves to a workspace method; printString does not
        sends = [t for t in toks if t[1] == 'name:' and 'declaration' not in t[3]]
        self.assertEqual(sends[0][2:], ('method', set()))
        if self.s.ws.image.loaded:
            self.assertEqual(self.find_tok(toks, 'printString')[2:], ('method', {'defaultLibrary'}))
            self.assertEqual(self.find_tok(toks, '#Object')[2:], ('class', {'defaultLibrary'}))

    def test_semantic_tokens_utf16(self):
        toks = self.tokens('Dog')
        # `name` follows an astral-plane character on the same line: the decoded
        # word only matches if the UTF-16 column is right
        line = [t for t in toks if t[1] == 'name']
        self.assertEqual(len(line), 1)
        self.assertEqual(line[0][2], 'property')

    def test_semantic_tokens_range(self):
        full = self.s.on_textDocument_semanticTokens_full({'textDocument': self.td('Animal')})['data']
        rng = self.s.on_textDocument_semanticTokens_range({
            'textDocument': self.td('Animal'),
            'range': {'start': {'line': 17, 'character': 0}, 'end': {'line': 20, 'character': 0}}})['data']
        self.assertTrue(0 < len(rng) < len(full))
        self.assertEqual(rng[0], 17)  # first token's line is absolute

    # -- folding ----------------------------------------------------------------------------
    def test_folding(self):
        folds = self.s.on_textDocument_foldingRange({'textDocument': self.td('Animal')})
        spans = {(f['startLine'], f['endLine']): f.get('kind') for f in folds}
        text = ANIMAL.split('\n')
        self.assertEqual(spans.get((0, 3)), 'comment')  # class comment
        self.assertIn((4, 14), spans)  # Class { ... }
        hdr = text.index('Animal >> name: aString age: anInteger [')
        end = hdr + text[hdr:].index(']')
        self.assertIn((hdr, end), spans)  # method, from its header line
        self.assertIn((hdr - 4, hdr - 1), spans)  # its multi-line metadata
        self.assertEqual(spans.get((hdr + 1, hdr + 2)), 'comment')
        self.assertIn((hdr + 6, hdr + 7), spans)  # multi-line block
        self.assertEqual(folds, sorted(folds, key=lambda f: (f['startLine'], -f['endLine'])))

    # -- signature help -----------------------------------------------------------------------
    def test_signature_help(self):
        p = self.at('Dog', "self name: 'x' ", len("self name: 'x' "))
        h = self.s.on_textDocument_signatureHelp(p)
        self.assertEqual(h['signatures'][0]['label'], 'name: aString age: anInteger')
        self.assertEqual(h['activeParameter'], 0)
        lab = h['signatures'][0]['label']
        a, b = h['signatures'][0]['parameters'][1]['label']
        self.assertEqual(lab[a:b], 'age: anInteger')
        p = self.at('Dog', '(1 + 2)', 1)  # inside the parenthesised argument of age:
        h = self.s.on_textDocument_signatureHelp(p)
        self.assertIsNone(h)
        p = self.at('Dog', '(1 + 2)')
        h = self.s.on_textDocument_signatureHelp(p)
        self.assertEqual(h['activeParameter'], 1)
        # receiver-aware: `Dog named:` is the class-side method inherited from Animal class
        h = self.s.on_textDocument_signatureHelp(self.at('Dog', "named: 'rex'", len('named: ')))
        self.assertEqual(h['signatures'][0]['label'], 'named: aString')
        self.assertIn('Animal class', h['signatures'][0]['documentation']['value'])
        # not in a keyword message
        self.assertIsNone(self.s.on_textDocument_signatureHelp(self.at('Dog', 'self speak', 5)))

    # -- implementation ----------------------------------------------------------------------
    def test_implementation(self):
        locs = self.s.on_textDocument_implementation(self.at('Dog', 'self speak', 6))
        self.assertEqual(sorted(os.path.basename(server.uri_to_path(x['uri'])) for x in locs),
                         ['Animal.class.st', 'Dog.class.st'])
        locs = self.s.on_textDocument_implementation(self.at('Dog', '#Animal', 2))
        self.assertEqual([os.path.basename(server.uri_to_path(x['uri'])) for x in locs], ['Dog.class.st'])

    # -- type hierarchy ------------------------------------------------------------------------
    def test_type_hierarchy(self):
        items = self.s.on_textDocument_prepareTypeHierarchy(self.at('Dog', 'self speak', 9))
        self.assertEqual(items[0]['name'], 'Dog')
        sup = self.s.on_typeHierarchy_supertypes({'item': items[0]})
        self.assertEqual(sup[0]['name'], 'Animal')
        self.assertTrue(sup[0]['uri'].endswith('Animal.class.st'))
        sub = self.s.on_typeHierarchy_subtypes({'item': sup[0]})
        self.assertEqual([x['name'] for x in sub], ['Dog'])
        if self.s.ws.image.loaded:
            obj = self.s.on_typeHierarchy_supertypes({'item': sup[0]})
            self.assertEqual(obj[0]['name'], 'Object')
            self.assertTrue(obj[0]['detail'].startswith('image'))
            # located at Animal's `#superclass : #Object`
            self.assertTrue(obj[0]['uri'].endswith('Animal.class.st'))
            self.assertEqual(obj[0]['range']['start']['line'], 6)
            proto = self.s.on_typeHierarchy_supertypes({'item': obj[0]})
            self.assertEqual(proto[0]['name'], 'ProtoObject')
            self.assertEqual(proto[0]['range'], obj[0]['range'])

    # -- call hierarchy ------------------------------------------------------------------------
    def test_call_hierarchy(self):
        dog_speak = self.s.on_textDocument_prepareCallHierarchy(self.at('Dog', 'speak ['))
        self.assertEqual([x['name'] for x in dog_speak], ['Dog >> speak'])
        inc = self.s.on_callHierarchy_incomingCalls({'item': dog_speak[0]})
        self.assertEqual([c['from']['name'] for c in inc], ['Dog >> bark'])
        # `self speak` in Dog>>bark resolves to Dog>>speak, so it doesn't call Animal>>speak
        animal_speak = self.s.on_textDocument_prepareCallHierarchy(self.at('Animal', 'speak ['))
        self.assertEqual(self.s.on_callHierarchy_incomingCalls({'item': animal_speak[0]}), [])
        bark = self.s.on_textDocument_prepareCallHierarchy(self.at('Dog', 'self speak', 2))
        self.assertEqual(bark[0]['name'], 'Dog >> bark')  # on `self`: the enclosing method
        out = self.s.on_callHierarchy_outgoingCalls({'item': bark[0]})
        names = [c['to']['name'] for c in out]
        self.assertIn('Dog >> speak', names)
        self.assertNotIn('Animal >> speak', names)
        self.assertIn('Animal >> name:age:', names)
        self.assertIn('Animal class >> named:', names)
        self.assertIn('#+', names)  # image-only selector, located at the send
        # prepare on a send: receiver-aware targets
        items = self.s.on_textDocument_prepareCallHierarchy(self.at('Dog', 'named:', 1))
        self.assertEqual([x['name'] for x in items], ['Animal class >> named:'])

    # -- code lens ------------------------------------------------------------------------------
    def test_code_lens(self):
        lenses = self.s.on_textDocument_codeLens({'textDocument': self.td('Animal')})
        titles = [x['command']['title'] for x in lenses]
        self.assertIn('1 sender · 2 implementors', titles)  # speak
        self.assertEqual(len(lenses), 4)

    # -- selection range --------------------------------------------------------------------------
    def test_selection_range(self):
        p = self.at('Dog', '(1 + 2)', 1)
        res = self.s.on_textDocument_selectionRange({'textDocument': p['textDocument'],
                                                     'positions': [p['position']]})
        text = self.s.ws.files[self.paths['Dog']].text
        li = self.s.lines(self.paths['Dog'])
        got = []
        node = res[0]
        while node:
            got.append(text[li.offset(node['range']['start']):li.offset(node['range']['end'])])
            node = node.get('parent')
        self.assertEqual(got[0], '1')
        self.assertEqual(got[1], '1 + 2')
        self.assertEqual(got[2], '(1 + 2)')
        self.assertEqual(got[3], "self name: 'x' age: (1 + 2)")
        self.assertTrue(got[4].startswith('self speak.') and got[4].endswith("named: 'rex'"))
        self.assertTrue(got[5].startswith('Dog >> bark ['))
        self.assertEqual(got[-1], text)

    # -- workspace symbols ---------------------------------------------------------------------------
    def test_fuzzy(self):
        name = 'getParentResourceManager'
        for q in ('gRM', 'getres', 'grm', 'gprm', 'ResourceMan', 'getParent'):
            self.assertIsNotNone(fuzzy_score(q, name), q)
        self.assertIsNone(fuzzy_score('xyz', name))
        self.assertGreater(fuzzy_score('gRM', name), fuzzy_score('gRM', 'aGreatRandomMess'))
        self.assertGreater(fuzzy_score('name', 'name'), fuzzy_score('name', 'name:age:'))

    def test_workspace_symbol(self):
        res = self.s.on_workspace_symbol({'query': 'nmag'})
        self.assertEqual(res[0]['name'], 'Animal >> name:age:')
        res = self.s.on_workspace_symbol({'query': 'Dog>>sp'})
        self.assertEqual([r['name'] for r in res], ['Dog >> speak'])
        res = self.s.on_workspace_symbol({'query': 'dog'})
        self.assertEqual(res[0]['name'], 'Dog')
        self.assertEqual(res[0]['kind'], 5)

    def test_document_symbol_details(self):
        syms = self.s.on_textDocument_documentSymbol({'textDocument': self.td('Animal')})
        kids = {c['name']: c for c in syms[0]['children']}
        self.assertEqual(kids['name:age:']['detail'], 'accessing')
        self.assertEqual(kids['Count']['kind'], 7)


@unittest.skipUnless(os.path.isdir(PROJECT), 'real project not available')
class RealProjectTest(unittest.TestCase):
    """Every feature runs without error on every file of the real project (read-only)."""

    def test_all_files(self):
        s = server.Server()
        s.send = lambda msg: None
        s.on_initialize({'rootUri': server.path_to_uri(PROJECT), 'capabilities': {}})
        s.on_initialized({})
        n = 0
        for path in sorted(s.ws.files):
            td = {'uri': server.path_to_uri(path)}
            text = s.ws.files[path].text
            lines = text.split('\n')
            data = s.on_textDocument_semanticTokens_full({'textDocument': td})['data']
            line = col = 0
            for i in range(0, len(data), 5):
                line += data[i]
                col = col + data[i + 1] if data[i] == 0 else data[i + 1]
                self.assertLessEqual(col + data[i + 2], len(lines[line].encode('utf-16-le')) // 2)
            n += len(data) // 5
            s.on_textDocument_foldingRange({'textDocument': td})
            s.on_textDocument_codeLens({'textDocument': td})
            li = s.lines(path)
            for off in range(0, len(text), 97):
                p = {'textDocument': td, 'position': li.pos(off)}
                s.on_textDocument_signatureHelp(p)
                s.on_textDocument_selectionRange({'textDocument': td, 'positions': [p['position']]})
                for item in s.on_textDocument_prepareCallHierarchy(p) or []:
                    s.on_callHierarchy_incomingCalls({'item': item})
                    s.on_callHierarchy_outgoingCalls({'item': item})
                for item in s.on_textDocument_prepareTypeHierarchy(p) or []:
                    s.on_typeHierarchy_supertypes({'item': item})
                    s.on_typeHierarchy_subtypes({'item': item})
                s.on_textDocument_implementation(p)
        self.assertGreater(n, 100)
        res = s.on_workspace_symbol({'query': 'gRM'})
        self.assertTrue(any('getParentResourceManager' in r['name'] for r in res[:5]))


class SubprocessTest(unittest.TestCase):
    """The real server process answers the new requests over stdio."""

    def test_over_stdio(self):
        try:
            from lsp_client import LspClient
        except ImportError:
            self.skipTest('tests/lsp_client.py not available')
        tmp = tempfile.mkdtemp(prefix='stls-features-')
        try:
            open(os.path.join(tmp, '.git-s-metadata'), 'w').close()
            p = os.path.join(tmp, 'Animal.class.st')
            with open(p, 'w') as fh:
                fh.write(ANIMAL)
            with LspClient(root=tmp) as c:
                caps = c.init_result['capabilities']
                self.assertTrue(caps['semanticTokensProvider']['full'])
                uri = c.open(p)
                data = c.request('textDocument/semanticTokens/full', {'textDocument': {'uri': uri}})['data']
                self.assertEqual(len(data) % 5, 0)
                self.assertGreater(len(data), 50)
                folds = c.request('textDocument/foldingRange', {'textDocument': {'uri': uri}})
                self.assertTrue(any(f['startLine'] == 4 for f in folds))
                # items go back to the server as JSON: their `data` must survive
                at = {'textDocument': {'uri': uri}, 'position': {'line': 37, 'character': 11}}  # speak decl
                items = c.request('textDocument/prepareCallHierarchy', at)
                self.assertEqual(items[0]['name'], 'Animal >> speak')
                out = c.request('callHierarchy/outgoingCalls', {'item': items[0]})
                self.assertEqual([x['to']['name'] for x in out], ['#subclassResponsibility'])
                items = c.request('textDocument/prepareTypeHierarchy', at)
                sup = c.request('typeHierarchy/supertypes', {'item': items[0]})
                if sup:
                    self.assertEqual(sup[0]['name'], 'Object')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
