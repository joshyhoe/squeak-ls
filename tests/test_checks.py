"""Tests for the diagnostics of analysis.Checker and the quick fixes in Server.fixes().

    python3 -m unittest discover -s ~/.local/share/smalltalk-ls/tests
"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from analysis import Image, Workspace  # noqa: E402

IMAGE: Image | None = None
ROOT = '/nonexistent-ws'


def setUpModule():
    global IMAGE
    IMAGE = Image.load(os.path.join(os.path.dirname(HERE), 'image.txt'))


def cls(name, superclass='Object', ivars=(), extra=''):
    iv = ''
    if ivars:
        iv = '\t#instVars : [\n' + ',\n'.join(f"\t\t'{v}'" for v in ivars) + '\n\t],\n'
    return (f'Class {{\n\t#name : #{name},\n\t#superclass : #{superclass},\n{iv}{extra}'
            f'\t#category : #Test\n}}\n')


def method(header, body, category='test'):
    return f'\n{{\n\t#category : #{category}\n}}\n{header} [\n{body}\n]\n'


class CheckTest(unittest.TestCase):
    def setUp(self):
        if not IMAGE.loaded:
            self.skipTest('no image.txt')
        self.ws = Workspace(None, IMAGE)
        self.ws.set_text(f'{ROOT}/src/Test/package.st', 'Package { #name : #Test }\n')

    def add(self, name, text):
        path = f'{ROOT}/src/Test/{name}.class.st'
        self.ws.set_text(path, text)
        return path

    def diags(self, path, code=None):
        return [d for d in self.ws.analysis(path).diags if code is None or d.code == code]

    def codes(self, path):
        return sorted(d.code for d in self.diags(path))

    def text_at(self, path, d):
        return self.ws.files[path].text[d.start:d.end]

    def fixes(self, path, d):
        import server
        s = server.Server()
        s.ws = self.ws
        return list(s.fixes(path, d))

    def apply(self, path, edit):
        """Apply a single-file WorkspaceEdit to the in-memory text (offsets via LineIndex)."""
        import server
        text = self.ws.files[path].text
        li = server.LineIndex(text, True)
        (uri, edits), = edit['changes'].items()
        self.assertEqual(server.uri_to_path(uri), path)
        for e in sorted(edits, key=lambda e: li.offset(e['range']['start']), reverse=True):
            a, b = li.offset(e['range']['start']), li.offset(e['range']['end'])
            text = text[:a] + e['newText'] + text[b:]
        return text


class MissingColon(CheckTest):
    def test_missing_colon_replaces_unknown_selector(self):
        p = self.add('Ship', cls('Ship') + method(
            'Ship >> acceleration', '\t^ 3') + method(
            'Ship >> maxSpeed', '\t^ 10') + method(
            'Ship >> step', '\t| c |\n\tc := (self maxSpeed - 2) min self acceleration.\n\t^ c'))
        self.assertEqual(self.codes(p), ['missing-colon'])
        d = self.diags(p, 'missing-colon')[0]
        self.assertIn("Missing ':' after #min?", d.message)
        self.assertIn('`self` is a pseudo-variable', d.message)
        (title, edit, preferred), = self.fixes(p, d)
        self.assertTrue(preferred)
        self.assertIn('min: self acceleration', self.apply(p, edit))

    def test_missing_colon_with_variable(self):
        p = self.add('A', cls('A') + method('A >> f: a with: otherValue', '\t^ a max otherValue'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'missing-colon')
        self.assertIn('`otherValue` is an argument', d.message)

    def test_missing_period(self):
        p = self.add('A', cls('A') + method('A >> foo', '\t^ 1') + method(
            'A >> bar', '\t| xyzzy |\n\txyzzy := 3.\n\tself foo\n\txyzzy printString'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'missing-period')
        self.assertIn('\tself foo.\n', self.apply(p, self.fixes(p, d)[0][1]))

    def test_missing_period_after_parenthesis(self):
        p = self.add('A', cls('A') + method('A >> foo', '\t^ 1') + method(
            'A >> bar', '\t| xyzzy |\n\txyzzy := 3.\n\t(self foo) "comment"\n\txyzzy printString'))
        d, = self.diags(p)
        self.assertIn('\t(self foo). "comment"\n', self.apply(p, self.fixes(p, d)[0][1]))

    def test_variable_named_like_a_selector_is_fine(self):
        p = self.add('A', cls('A', ivars=['items']) + method(
            'A >> count', '\t| size |\n\tsize := items size.\n\t^ size'))
        self.assertEqual(self.codes(p), [])


class Precedence(CheckTest):
    def test_nested_keyword_message(self):
        self.add('Loader', cls('Loader') + method('Loader class >> loadX: aName', '\t^ aName'))
        p = self.add('Sprite', cls('Sprite', 'SketchMorph') + method(
            'Sprite >> setUp', "\tself form: Loader loadX: 'a'"))
        d, = self.diags(p)
        self.assertEqual(d.code, 'precedence')
        text = self.apply(p, self.fixes(p, d)[0][1])
        self.assertIn("self form: (Loader loadX: 'a')", text)

    def test_image_class_instead_of_workspace_class(self):
        # FactoryGUI: `ResourceManager new set: #diamonds to: 10` -- ResourceManager is an
        # unrelated image class; the project's GameResourceManager implements #set:to:
        self.add('GameResourceManager', cls('GameResourceManager') + method(
            'GameResourceManager >> set: aType to: anAmount', '\t^ self'))
        p = self.add('Gui', cls('Gui') + method(
            'Gui >> reference', '\t^ (ResourceManager new\n\t\tset: #diamonds to: 10)'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'dnu')
        self.assertIn('a ResourceManager does not understand #set:to:', d.message)
        self.assertIn('implemented by GameResourceManager', d.message)
        self.assertIn('Did you mean GameResourceManager?', d.message)
        title, edit, _ = self.fixes(p, d)[0]
        self.assertEqual(title, 'Change to GameResourceManager')
        self.assertIn('(GameResourceManager new', self.apply(p, edit))

    def test_no_precedence_when_whole_selector_exists_below(self):
        self.add('Sub', cls('Sub', 'Base') + method('Sub >> at: i put: x', '\t^ x'))
        p = self.add('Base', cls('Base') + method(
            'Base >> copyFrom: other', '\tself at: 1 put: (other at: 1).\n\tself at: 2 put: other size'))
        self.assertEqual(self.codes(p), [])


class Inference(CheckTest):
    def setUp(self):
        super().setUp()
        self.add('Widget', cls('Widget') + method('Widget >> frobnicate', '\t^ 1'))

    def test_temp_from_new(self):
        p = self.add('A', cls('A') + method(
            'A >> run', '\t| c |\n\tc := OrderedCollection new.\n\tc frobnicate'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'dnu')
        self.assertIn('an OrderedCollection (from `c := OrderedCollection new`) does not understand '
                      '#frobnicate', d.message)

    def test_temp_from_literal(self):
        p = self.add('A', cls('A') + method('A >> run', "\t| s |\n\ts := 'abc'.\n\t^ s frobnicate"))
        d, = self.diags(p)
        self.assertIn("a ByteString (from `s := 'abc'`)", d.message)

    def test_disagreeing_assignments(self):
        p = self.add('A', cls('A') + method(
            'A >> run: x', '\t| c |\n\tc := OrderedCollection new.\n\tx ifTrue: [c := Widget new].'
                           '\n\tc frobnicate'))
        self.assertEqual(self.codes(p), [])

    def test_assigned_from_unknown(self):
        p = self.add('A', cls('A') + method(
            'A >> run', '\t| c |\n\tc := OrderedCollection new.\n\tc := c copy.\n\tc frobnicate'))
        self.assertEqual(self.codes(p), [])

    def test_nil_assignment_is_ignored_but_nil_messages_are_fine(self):
        p = self.add('A', cls('A') + method(
            'A >> run', '\t| c |\n\tc := nil.\n\tc := Set new.\n\tc ifNil: [^ 1].\n\tc frobnicate'))
        d, = self.diags(p)
        self.assertIn('a Set (from `c := Set new`)', d.message)

    def test_ivar_assigned_everywhere_alike(self):
        p = self.add('A', cls('A', ivars=['items']) + method(
            'A >> initialize', '\titems := OrderedCollection new') + method(
            'A >> run', '\t^ items frobnicate'))
        d, = self.diags(p)
        self.assertIn('an OrderedCollection (from `items := OrderedCollection new` in #initialize)',
                      d.message)
        self.assertNotIn('create', d.data)  # OrderedCollection is not ours

    def test_ivar_assigned_in_subclass_or_setter(self):
        p = self.add('A', cls('A', ivars=['items', 'other']) + method(
            'A >> initialize', '\titems := OrderedCollection new.\n\tother := Set new') + method(
            'A >> other: x', '\tother := x') + method(
            'A >> run', '\titems frobnicate.\n\tother frobnicate'))
        self.add('B', cls('B', 'A') + method('B >> initialize', '\titems := Widget new'))
        self.assertEqual(self.codes(p), [])

    def test_new_overridden_to_answer_something_else(self):
        self.add('Fac', cls('Fac') + method('Fac class >> new', '\t^ Widget basicNew'))
        p = self.add('A', cls('A') + method(
            'A >> run', '\t| f |\n\tf := Fac new.\n\tf frobnicate.\n\tFac new frobnicate'))
        self.assertEqual(self.codes(p), [])

    def test_new_on_abstract_class_answering_subclass(self):
        # the selector is implemented in a subclass, so `X new` may answer one of those
        self.add('Shape', cls('Shape') + method('Shape >> area', '\t^ 0'))
        self.add('Circle', cls('Circle', 'Shape') + method('Circle >> radius', '\t^ 1'))
        p = self.add('A', cls('A') + method('A >> run', '\t| s |\n\ts := Shape new.\n\t^ s radius'))
        self.assertEqual(self.codes(p), [])


class NilTemps(CheckTest):
    def test_never_assigned(self):
        p = self.add('A', cls('A') + method(
            'A >> run', '\t| rm cost |\n\tcost := self costOf: rm.\n\t^ rm foo: cost') + method(
            'A >> costOf: x', '\t^ 1') + method('A >> foo: x', '\t^ x'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'unassigned-temp')
        self.assertEqual(self.text_at(p, d), 'rm')
        self.assertIn('never assigned', d.message)

    def test_read_before_assignment(self):
        p = self.add('A', cls('A') + method(
            'A >> run', '\t| x |\n\tx printString.\n\tx := 3.\n\t^ x'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'nil-temp')
        self.assertEqual(d.start, self.ws.files[p].text.index('x printString'))

    def test_self_referencing_assignment(self):
        p = self.add('A', cls('A') + method('A >> run', '\t| x |\n\tx := x + 1.\n\t^ x'))
        self.assertEqual(self.codes(p), ['nil-temp'])

    def test_blocks_and_nil_tests_are_not_flagged(self):
        p = self.add('A', cls('A') + method(
            'A >> a', '\t| x |\n\t#(1 2) do: [:e | x := e].\n\t^ x') + method(
            'A >> b', '\t| x |\n\tx ifNil: [x := 3].\n\t^ x') + method(
            'A >> c', '\t| x |\n\t[x := 3] value.\n\t^ x printString') + method(
            'A >> d', '\t| x y |\n\ty := [x].\n\tx := 3.\n\t^ y value') + method(
            'A >> e', '\t| x |\n\tx := 0.\n\t1 to: 3 do: [:i | x := x + i].\n\t^ x'))
        self.assertEqual(self.codes(p), [])

    def test_pragma_error_temp(self):
        p = self.add('A', cls('A') + method('A >> prim', '\t<primitive: 60 error: ec>\n\t^ ec'))
        self.assertEqual(self.codes(p), [])


class Unreachable(CheckTest):
    def test_after_return(self):
        p = self.add('A', cls('A') + method('A >> run', '\t^ (1 + 2).\n\tself halt.\n\t^ 3'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'unreachable')
        self.assertTrue(d.unnecessary)
        self.assertEqual(self.text_at(p, d), 'self halt.\n\t^ 3')
        (title, edit, _), = self.fixes(p, d)
        self.assertIn('A >> run [\n\t^ (1 + 2)\n]', self.apply(p, edit))

    def test_both_branches_return(self):
        p = self.add('A', cls('A') + method(
            'A >> run: x', '\tx ifTrue: [^ 1] ifFalse: [^ 2].\n\t^ 3'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'unreachable')
        self.assertIn('both branches', d.message)

    def test_in_block(self):
        p = self.add('A', cls('A') + method('A >> run: x', '\tx do: [:e | ^ e. e halt].\n\t^ 3'))
        d, = self.diags(p)
        self.assertEqual(d.code, 'unreachable')
        self.assertIn('x do: [:e | ^ e]', self.apply(p, self.fixes(p, d)[0][1]))

    def test_conditional_return_is_fine(self):
        p = self.add('A', cls('A') + method('A >> run: x', '\tx ifTrue: [^ 1].\n\t^ 3'))
        self.assertEqual(self.codes(p), [])


class UnusedFields(CheckTest):
    def test_unused_ivar(self):
        p = self.add('A', cls('A', ivars=['used', 'unused', 'bySub', 'reflected']) + method(
            'A >> used', '\t^ used'))
        self.add('B', cls('B', 'A') + method('B >> foo', '\t^ bySub'))
        self.add('C', cls('C') + method('C >> peek: a', "\t^ a instVarNamed: 'reflected'"))
        ds = self.diags(p, 'unused-field')
        self.assertEqual([self.text_at(p, d) for d in ds], ['unused'])
        self.assertEqual(ds[0].severity, 4)
        text = self.apply(p, self.fixes(p, ds[0])[0][1])
        self.assertIn("'used',\n\t\t'bySub'", text)

    def test_class_with_image_subclasses_is_skipped(self):
        # a workspace copy of an image class that has subclasses the workspace doesn't contain
        p = self.add('Morph', cls('Morph', ivars=['bounds', 'owner']))
        self.assertEqual(self.diags(p, 'unused-field'), [])


class SideConfusion(CheckTest):
    def test_instance_method_from_class_side(self):
        p = self.add('A', cls('A') + method('A >> greet', '\t^ 1') + method(
            'A class >> make', '\t^ self greet'))
        d, = self.diags(p)
        self.assertIn('#greet is an instance-side method of A', d.message)
        self.assertIn('`self new greet`', d.message)
        title, edit, preferred = self.fixes(p, d)[0]
        self.assertTrue(preferred)
        self.assertIn('^ self new greet', self.apply(p, edit))

    def test_class_method_from_instance_side(self):
        p = self.add('A', cls('A') + method('A class >> defaultSize', '\t^ 1') + method(
            'A >> size', '\t^ self defaultSize'))
        d, = self.diags(p)
        self.assertIn('class-side method of A', d.message)
        self.assertIn('^ self class defaultSize', self.apply(p, self.fixes(p, d)[0][1]))

    def test_instance_method_sent_to_class_name(self):
        self.add('A', cls('A') + method('A >> greet', '\t^ 1'))
        p = self.add('B', cls('B') + method('B >> run', '\t^ A greet'))
        d, = self.diags(p)
        self.assertIn('`A new greet`', d.message)

    def test_super_dnu(self):
        p = self.add('A', cls('A') + method('A >> printOn: s', '\tsuper frobnicateZ: s') + method(
            'A >> frobnicateZ: s', '\t^ s'))
        d, = self.diags(p)
        self.assertIn('super (Object) does not understand #frobnicateZ:', d.message)


class CreateMethod(CheckTest):
    def test_create_method_stub(self):
        self.add('Other', cls('Other') + method('Other >> frobnicateWith: a and: b', '\t^ a'))
        p = self.add('A', cls('A', ivars=['position']) + method(
            'A >> run', "\t^ self frobnicateWith: position and: 'x'"))
        d, = self.diags(p)
        title, edit, _ = [f for f in self.fixes(p, d) if f[0].startswith('Create')][0]
        self.assertEqual(title, 'Create method #frobnicateWith:and: in A')
        text = self.apply(p, edit)
        self.assertTrue(text.endswith(
            "]\n\n{\n\t#category : #'as yet unclassified'\n}\n"
            "A >> frobnicateWith: aPosition and: aString [\n\n\tself shouldBeImplemented\n]\n"))
        self.ws.set_text(p, text)
        self.assertEqual(self.codes(p), [])


class Idioms(CheckTest):
    def test_common_idioms_are_quiet(self):
        p = self.add('A', cls('A', 'Morph') + method('A >> run', '\t| c |\n'
            "\tc := OrderedCollection new add: 1; add: 2; yourself.\n"
            "\t(Smalltalk at: #Transcript) show: 'x'.\n"
            "\tthisContext sender printString.\n"
            "\t#(foo bar #baz) do: [:e | e printString].\n"
            "\tself class instanceVariableNames: 'a'.\n"
            "\tObject subclass: #Foo instanceVariableNames: '' classVariableNames: '' poolDictionaries: '' "
            "category: 'X'.\n"
            "\tself perform: #frobnicateQ with: 1.\n"
            "\t^ c"))
        self.assertEqual(self.codes(p), [])

    def test_underscore_assignment_and_radix_float(self):
        p = self.add('A', cls('A') + method(
            'A >> run', "\t| x |\n\tx _ 2r0.1e-3 asIEEE32BitWord.\n\t^ x"))
        self.assertEqual(self.codes(p), [])

    def test_class_changing_reflection_disables_inference(self):
        self.add('Widget', cls('Widget') + method('Widget >> frobnicate', '\t^ 1'))
        p = self.add('A', cls('A') + method(
            'A >> run', '\t| r |\n\tr := ByteArray new: 4.\n\tWidget adoptInstance: r.\n'
                        '\t^ r frobnicate'))
        self.assertEqual(self.codes(p), [])

    def test_ivar_named_like_proxy_message(self):
        # UserInterfaceTheme answers properties via doesNotUnderstand:
        p = self.add('A', cls('A', 'Morph', ivars=['zorkColor']) + method(
            'A >> setUp', '\tzorkColor := self userInterfaceTheme zorkColor'))
        self.assertNotIn('var-as-selector', self.codes(p))
        self.assertNotIn('missing-colon', self.codes(p))

    def test_class_name_after_missing_period(self):
        p = self.add('A', cls('A') + method('A >> foo', '\t^ 1') + method(
            'A >> run', "\tself foo\n\tTranscript show: 'x'"))
        d, = self.diags(p)
        self.assertEqual(d.code, 'missing-period')
        self.assertIn('Transcript', d.message)

    def test_workspace_pool_variables(self):
        self.add('Consts', cls('Consts', 'SharedPool', extra="\t#classVars : [\n\t\t'Red',\n\t\t'Blue'\n\t],\n")
                 + method('Consts class >> initialize', '\tRed := 1'))
        p = self.add('A', cls('A', extra="\t#pools : [\n\t\t'Consts'\n\t],\n") + method(
            'A >> run', '\t^ Red + Blue + Green'))
        d, = self.diags(p)
        self.assertEqual(self.text_at(p, d), 'Green')
        self.assertEqual(self.diags(f'{ROOT}/src/Test/Consts.class.st'), [])

    def test_pools_soften_undeclared(self):
        p = self.add('A', cls('A', extra="\t#pools : [\n\t\t'TextConstants'\n\t],\n") + method(
            'A >> run', '\t^ Centered'))
        d, = self.diags(p)
        self.assertEqual(d.severity, 3)
        self.assertIn('pool TextConstants', d.message)


if __name__ == '__main__':
    unittest.main()
