"""Tests for formatter.py:  python3 -m unittest discover -s ~/.local/share/smalltalk-ls/tests"""
import glob
import os
import random
import re
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import formatter as F  # noqa: E402
from formatting import text_edits  # noqa: E402

CORPUS = os.environ.get('SMALLTALK_LS_CORPUS', os.path.expanduser('~/git/swa2026-27-group19/src'))


def method(body: str, header: str = 'Foo >> bar [') -> str:
    return 'Class {\n\t#name : #Foo,\n\t#superclass : #Object,\n\t#category : #Test\n}\n\n' + \
        header + '\n' + body + '\n]\n'


def body_of(text: str) -> str:
    """The formatted method body lines (between header and closing bracket)."""
    lines = text.split('\n')
    i = next(k for k, l in enumerate(lines) if '>>' in l)
    return '\n'.join(lines[i + 1:-2])


class Safety:
    def assertSafe(self, text: str) -> str:
        out = F.format_text(text)
        self.assertEqual(re.sub(r'\s+', '', text), re.sub(r'\s+', '', out))
        self.assertEqual(F.signature(text, False), F.signature(out, False))
        if '\\' not in text:
            self.assertEqual(F.signature(text, True), F.signature(out, True))
        self.assertEqual(F.format_text(out), out, 'not idempotent')
        return out


class TestLayout(unittest.TestCase, Safety):
    def test_definition_layout(self):
        src = ('Class {\n#name:#Foo,\n  #superclass : #Bar,\n\t#instVars : [ \'a\', \'b\' ],\n'
               '#category : #\'Game-X\' }\n')
        self.assertEqual(self.assertSafe(src),
                         'Class {\n\t#name: #Foo,\n\t#superclass : #Bar,\n\t#instVars : [\n'
                         '\t\t\'a\',\n\t\t\'b\'\n\t],\n\t#category : #\'Game-X\'\n}\n')

    def test_metadata_header_and_blank_lines(self):
        src = ('\n\nClass { #name : #Foo, #superclass : #Object }\n\n\n\n'
               '{ #category : #foo, #\'squeak_changestamp\' : \'x 1/1/2026 10:00\' }\n\n'
               'Foo class>>  bar:a   baz:b [\n\n\n\t^a\n\n\n]\nFoo >> c [ ^ 1 ]   \n\n\n')
        self.assertEqual(self.assertSafe(src),
                         'Class {\n\t#name : #Foo,\n\t#superclass : #Object\n}\n\n'
                         '{\n\t#category : #foo,\n\t#\'squeak_changestamp\' : \'x 1/1/2026 10:00\'\n}\n'
                         'Foo class >> bar: a baz: b [\n\n\t^ a\n]\n\nFoo >> c [ ^ 1 ]\n')

    def test_class_comment_verbatim(self):
        src = '"\nA comment with ""quotes"" and \'x\'  \n"\nClass {\n\t#name : #Foo\n}\n'
        self.assertEqual(self.assertSafe(src), src)

    def test_package_and_extension(self):
        self.assertEqual(self.assertSafe('Package { #name : #Game }'), 'Package {\n\t#name : #Game\n}\n')
        src = 'Extension { #name : #Object }\n\n{ #category : #x }\nObject>>foo [ ^1 ]\n'
        self.assertEqual(self.assertSafe(src),
                         'Extension {\n\t#name : #Object\n}\n\n{\n\t#category : #x\n}\nObject >> foo [ ^ 1 ]\n')

    def test_indentation(self):
        src = method('''      x := 3.
  (a foo)
   ifTrue: [
  y
     bar.
  ]
  ifFalse: [ z ].
	Transcript
show: 'a';
     cr''')
        self.assertEqual(body_of(self.assertSafe(src)), '''\tx := 3.
\t(a foo)
\t\tifTrue: [
\t\t\ty
\t\t\t\tbar.
\t\t]
\t\tifFalse: [ z ].
\tTranscript
\t\tshow: 'a';
\t\tcr''')

    def test_closer_on_content_line_reopens_at_statement_level(self):
        src = method('''	((a foo)
	    and: [ b
	    and: [ c ] ]) ifTrue: [
	    d
	].''')
        self.assertEqual(body_of(self.assertSafe(src)), '''\t((a foo)
\t\tand: [ b
\t\t\t\tand: [ c ] ]) ifTrue: [
\t\td
\t].''')

    def test_block_params_and_temps(self):
        src = method('''	|a b|
	a := [:x :y|x+y].
	b := coll collect: [:each|
each foo].
	^ [:x || t | t := x. t]''')
        self.assertEqual(body_of(self.assertSafe(src)), '''\t| a b |
\ta := [ :x :y | x + y ].
\tb := coll collect: [ :each |
\t\teach foo ].
\t^ [ :x || t | t := x. t ]''')

    def test_block_spacing_follows_user(self):
        out = body_of(self.assertSafe(method('\ta := [x foo]. b := [  x foo]. c := [x foo ]. d := []. e := [ ].')))
        self.assertEqual(out, '\ta := [x foo]. b := [ x foo ]. c := [ x foo ]. d := []. e := [ ].')

    def test_operators_keywords_parens(self):
        out = body_of(self.assertSafe(method('\t^self foo:1 bar:#baz qux:( 3+4)*2 , \'x\' ; yourself .')))
        self.assertEqual(out, "\t^ self foo: 1 bar: #baz qux: (3 + 4) * 2 , 'x'; yourself.")

    def test_negative_literals_never_split(self):
        out = body_of(self.assertSafe(method('\ta := 3 - -1. b := 3-1. c := -1 abs. d := (-1 @ -2)+( 3@-4). e := x foo:-5.')))
        self.assertEqual(out, '\ta := 3 - -1. b := 3 - 1. c := -1 abs. d := (-1 @ -2) + (3 @ -4). e := x foo: -5.')

    def test_literals_untouched(self):
        src = method("\t^ #(a #(b   c) $a 'x  y' #foo:bar: 1.5s2 16r1F -1 #+ #[1 2])   ,  #[1   2 255] , {1. 2.3e-4. -4} , #+")
        out = body_of(self.assertSafe(src))
        self.assertEqual(out, "\t^ #(a #(b c) $a 'x  y' #foo:bar: 1.5s2 16r1F -1 #+ #[1 2]) , #[1 2 255] , {1. 2.3e-4. -4} , #+")

    def test_chars_strings_comments(self):
        src = method("\tx := 'a ] \"q\" ''e''' , ']' , $] asString , $' asString , $\" asString , $  asString.\n"
                     "\t\"comment ' with ] stuff\"   y := x.")
        out = body_of(self.assertSafe(src))
        self.assertIn("x := 'a ] \"q\" ''e''' , ']' , $] asString , $' asString , $\" asString , $  asString.", out)
        self.assertIn('\t"comment \' with ] stuff" y := x.', out)

    def test_multiline_string_and_comment_verbatim(self):
        src = method('''	Transcript show: 'multi
  line
	string' ; cr.
	"multi
     comment"   ^ self''')
        out = body_of(self.assertSafe(src))
        self.assertEqual(out, '''\tTranscript show: 'multi
  line
	string' ; cr.
\t"multi
     comment"   ^ self''')

    def test_pragmas_and_empty_temps(self):
        src = method('\t<primitive:   60>\n\t<foo: #bar   baz: 1>\n\t||\n\t^self')
        self.assertEqual(body_of(self.assertSafe(src)), '\t<primitive: 60>\n\t<foo: #bar baz: 1>\n\t||\n\t^ self')

    def test_empty_and_comment_only_methods(self):
        self.assertEqual(self.assertSafe(method('')), method('')[:-3] + ']\n')
        self.assertEqual(body_of(self.assertSafe(method('\n\n   "only a comment"   \n\n'))), '\n\t"only a comment"')

    def test_blank_lines(self):
        src = method('\n\n\ta := 1.\n\n\n\n\tb := 2.\n\t\n\n')
        self.assertEqual(body_of(self.assertSafe(src)), '\n\ta := 1.\n\n\tb := 2.')

    def test_parse_errors_left_alone(self):
        good = 'Foo >> ok [\n  ^1\n]'
        bad = 'Foo >> broken [\n  ^ 1 +\n]'
        src = 'Class {\n\t#name : #Foo,\n\t#superclass : #Object\n}\n\n' + bad + '\n\n' + good + '\n'
        out = self.assertSafe(src)
        self.assertIn(bad, out)
        self.assertIn('Foo >> ok [\n\t^ 1\n]', out)
        garbage = 'Class { #name : #Foo, #superclass : #Object,, }\nFoo>>x [ ^1 ]'
        # the broken definition is kept as is, the method is still formatted
        self.assertEqual(F.format_text(garbage),
                         'Class { #name : #Foo, #superclass : #Object,, }\n\nFoo >> x [ ^ 1 ]\n')
        self.assertEqual(F.format_text('not tonel at all  '), 'not tonel at all  ')

    def test_comments_in_definition_left_alone(self):
        src = 'Class {\n#name : #Foo, "why"\n#superclass : #Object\n}\n'
        self.assertEqual(self.assertSafe(src), src)

    def test_range(self):
        src = method('\t^1', 'Foo >> a [') + '\nFoo >> b [\n\t^2\n]\n'
        start = src.index('Foo >> b')
        out = F.format_range(src, start, start + 3)
        self.assertIn('Foo >> a [\n\t^1\n]', out)
        self.assertIn('Foo >> b [\n\t^ 2\n]', out)

    def test_text_edits(self):
        old, new = 'a\nb  c\nd\n', 'a\nb c\nd\n'
        edits = text_edits(old, new)
        self.assertEqual(edits, [(4, 5, '')])
        for old, new in [('x', 'x'), ('', 'a\n'), ('a\n\n\nb', 'a\n\nb\n'), ('1\n2\n3', '0\n2\n4\n')]:
            out = old
            for s, e, t in sorted(text_edits(old, new), reverse=True):
                out = out[:s] + t + out[e:]
            self.assertEqual(out, new)


class TestCorpus(unittest.TestCase, Safety):
    def files(self):
        fs = sorted(glob.glob(os.path.join(CORPUS, '**', '*.st'), recursive=True))
        if not fs:
            self.skipTest(f'no corpus at {CORPUS}')
        return fs

    def test_corpus_safe_and_idempotent(self):
        for p in self.files():
            with self.subTest(p), open(p, encoding='utf-8', newline='') as fh:
                text = fh.read()
                out = self.assertSafe(text)
                self.assertTrue(out.endswith('\n') and not out.endswith('\n\n'))

    def test_whitespace_fuzz(self):
        rnd = random.Random(42)
        files = self.files()
        for _ in range(60):
            p = rnd.choice(files)
            with open(p, encoding='utf-8', newline='') as fh:
                text = fh.read()
            toks, _ = F.lex(text, False)
            if len(toks) < 3:
                continue
            cuts = sorted(rnd.sample(range(1, len(toks)), min(len(toks) - 1, 25)))
            parts, prev = [], 0
            for c in cuts:
                parts += [text[prev:toks[c - 1].end], rnd.choice([' ', '', '\n', '\t\t', '\n\n\t', '  '])]
                prev = toks[c].start
            parts.append(text[prev:])
            self.assertSafe(''.join(parts))

    def test_speed(self):
        files = self.files()
        text = ''.join(open(p, encoding='utf-8').read() for p in files)
        # one big class: the first file's definition plus every method
        defn = open(files[0], encoding='utf-8').read()
        methods = re.findall(r'(?ms)^\{\n\t#category.*?^\]$', text)
        big = defn + '\n' + '\n\n'.join(methods) + '\n'
        lines = big.count('\n')
        t0 = time.perf_counter()
        F.format_text(big)
        ms = (time.perf_counter() - t0) * 1000 * 1000 / max(lines, 1)
        self.assertLess(ms, 100, f'{ms:.0f} ms per 1000 lines')


if __name__ == '__main__':
    unittest.main()
