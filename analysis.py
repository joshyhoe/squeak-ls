"""Workspace index and semantic analysis for smalltalk-ls.

The workspace (all Tonel .st files under the project root) is combined with an
optional dump of the Squeak image (image.txt, written by dump-image.sh) so that
superclasses, inherited instance variables, globals and selectors from the image
are known. Without a dump, checks that need that knowledge are skipped or softened.
"""
from __future__ import annotations

import bisect
import difflib
import os
import re
from dataclasses import dataclass, field

from tonel import (ERROR, HINT, INFO, WARNING, Assign, Block, Brace, Cascade, CascadeRef, ClassDef,
                   Decl, Diag, Lexer, Lit, MethodDef, Node, Return, Send, TonelFile, Var, parse_tonel)

PSEUDO = {
    'self': 'the receiver of the current method',
    'super': 'the receiver, with method lookup starting in the superclass',
    'thisContext': 'the current execution context',
    'true': 'the Boolean true', 'false': 'the Boolean false', 'nil': 'the UndefinedObject nil',
}

# Used only when no image dump is available.
FALLBACK_GLOBALS = set('''
Object ProtoObject Boolean True False UndefinedObject Behavior Class Metaclass ClassDescription
Smalltalk Transcript Display World Sensor Processor Undeclared ActiveWorld ActiveHand ActiveEvent
Number Integer SmallInteger LargePositiveInteger LargeNegativeInteger Float Fraction ScaledDecimal
Character String Symbol ByteString WideString Text Collection SequenceableCollection
ArrayedCollection Array ByteArray OrderedCollection SortedCollection Set IdentitySet Bag Dictionary
IdentityDictionary Association Interval LinkedList Stream ReadStream WriteStream ReadWriteStream
Point Rectangle Color Form ColorForm Cursor DisplayScreen BitBlt Pen Morph BorderedMorph
RectangleMorph EllipseMorph ImageMorph SketchMorph StringMorph TextMorph AlignmentMorph
SystemWindow PasteUpMorph ScrollPane PluggableListMorph Project Preferences FileDirectory
FileStream StandardFileStream MultiByteFileStream ImageReadWriter PNGReadWriter JPEGReadWriter2
GIFReadWriter Error Exception Warning ZeroDivide MessageNotUnderstood Notification Halt
BlockClosure FullBlockClosure Message MessageSend WeakArray Random Date Time DateAndTime Duration
Delay Semaphore Process SharedQueue Mutex Monitor TestCase TestResult TestSuite MorphicEvent
MouseEvent KeyboardEvent MouseButtonEvent HandMorph Model SystemNavigation SystemOrganization
'''.split())

SEVERITY_NAME = {ERROR: 'error', WARNING: 'warning', INFO: 'info', HINT: 'hint'}


# --------------------------------------------------------------------------- image dump


@dataclass(slots=True)
class ImgClass:
    name: str
    superclass: str | None
    category: str
    ivars: list[str]
    cvars: list[str]
    civars: list[str]
    comment: str
    isel: set[str] = field(default_factory=set)
    ksel: set[str] = field(default_factory=set)


class Image:
    def __init__(self) -> None:
        self.classes: dict[str, ImgClass] = {}
        self.globals: set[str] = set()
        self.selectors: set[str] = set()
        self.loaded = False
        self.path: str | None = None

    @classmethod
    def load(cls, path: str) -> 'Image':
        img = cls()
        img.path = path
        if not os.path.isfile(path):
            return img
        cur: ImgClass | None = None
        with open(path, encoding='utf-8', errors='replace') as fh:
            for line in fh:
                parts = line.rstrip('\r\n').split('\t')
                tag = parts[0]
                if tag == 'I' and cur is not None and len(parts) > 1:
                    cur.isel.add(parts[1])
                elif tag == 'K' and cur is not None and len(parts) > 1:
                    cur.ksel.add(parts[1])
                elif tag == 'C' and len(parts) >= 7:
                    parts += [''] * (8 - len(parts))
                    cur = ImgClass(parts[1], parts[2] or None, parts[3], parts[4].split(),
                                   parts[5].split(), parts[6].split(), parts[7])
                    img.classes[cur.name] = cur
                elif tag == 'G' and len(parts) > 1:
                    img.globals.add(parts[1])
        for c in img.classes.values():
            img.selectors |= c.isel
            img.selectors |= c.ksel
        img.loaded = bool(img.classes)
        return img

    def subclasses_of(self, name: str) -> list[str]:
        """Direct subclasses in the image (built lazily, the dump never changes)."""
        subs = getattr(self, '_subs', None)
        if subs is None:
            subs = {}
            for c in self.classes.values():
                if c.superclass:
                    subs.setdefault(c.superclass, []).append(c.name)
            self._subs = subs
        return subs.get(name, [])


# --------------------------------------------------------------------------- results


@dataclass(slots=True, eq=False)
class Binding:
    name: str
    kind: str  # arg temp blockarg
    start: int
    end: int
    reads: int = 0
    writes: int = 0


@dataclass(slots=True)
class Occ:
    """Something nameable at a source position, used by hover/definition/references."""
    start: int
    end: int
    kind: str  # local field class global pseudo selector symbol undeclared
    name: str
    binding: Binding | None = None
    owner: str | None = None  # field: declaring class; selector decl: method class
    side: str = 'instance'
    recv: tuple | None = None  # selector send: (class, side, how)
    decl: bool = False
    method: MethodDef | None = None


@dataclass(slots=True, eq=False)
class Scope:
    start: int
    end: int
    bindings: dict[str, Binding]
    parent: 'Scope | None'
    method: MethodDef

    def lookup(self, name: str) -> Binding | None:
        s: Scope | None = self
        while s is not None:
            b = s.bindings.get(name)
            if b is not None:
                return b
            s = s.parent
        return None


@dataclass
class Analysis:
    diags: list[Diag]
    occs: list[Occ]
    scopes: list[Scope]
    _starts: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.occs.sort(key=lambda o: o.start)
        self._starts = [o.start for o in self.occs]

    def occ_at(self, offset: int) -> Occ | None:
        i = bisect.bisect_right(self._starts, offset) - 1
        # selector parts can be adjacent to other occurrences; check a couple back
        for j in range(i, max(i - 3, -1), -1):
            o = self.occs[j]
            if o.start <= offset <= o.end:
                return o
        return None

    def scopes_at(self, offset: int) -> list[Scope]:
        return [s for s in self.scopes if s.start < offset <= s.end]


@dataclass(slots=True)
class ClassInfo:
    name: str
    superclass: str | None
    ivars: list[str]
    cvars: list[str]
    civars: list[str]
    category: str
    comment: str
    source: str  # workspace image fallback
    definition: ClassDef | None = None
    path: str | None = None
    is_trait: bool = False


@dataclass(eq=False)
class SourceFile:
    path: str
    text: str
    tonel: TonelFile
    version: int = 0
    mtime: float = 0.0
    analysis: Analysis | None = None
    analysis_key: tuple = ()
    iface: tuple | None = None  # interface(tonel), see Workspace.set_text
    deps: set | None = None  # index entries the analysis looked up, see interface()
    dep_version: int = 0  # bumped when one of those changes


def interface(t: TonelFile) -> tuple:
    """What any file's analysis may depend on in *other* files, without positions: the
    class definition source, the (class, side, selector, category) of every method, and
    whether/how the file uses reflective instVarAt:/instVarNamed: access.

    Incremental re-checking (see Workspace.set_text/analysis) relies on this contract:
      - an edit that changes interface() bumps Workspace.gen: everything is re-checked;
      - otherwise only the edited file is re-checked, plus the files whose analysis looked
        up one of its entries in ws.files, ws.methods or ws.implementors (with .get or [],
        recorded in SourceFile.deps), e.g. to read a method body of another class.
    So Checker code may use anything covered here freely (iterating ws.files for it too),
    but must reach other files' method bodies/text through those lookups."""
    d = t.definition
    dkey = None if d is None else (d.kind, d.name, t.text[d.span[0]:d.span[1]], d.comment)
    reflective = ('instVarAt:' in t.text, t.text if 'instVarNamed:' in t.text else None)
    return (dkey, tuple((m.class_name, m.class_side, m.selector, m.category) for m in t.methods),
            reflective)


class _Tracked(dict):
    """A Workspace index (files, methods, implementors). While an analysis runs, the keys
    it looks up are recorded (as (tag, key)) so edits there re-check that analysis."""
    __slots__ = ('ws', 'tag')

    def __init__(self, ws: 'Workspace', tag: str) -> None:
        super().__init__()
        self.ws = ws
        self.tag = tag

    def get(self, key, default=None):
        reads = self.ws._reads
        if reads is not None:
            reads.add((self.tag, key))
        return dict.get(self, key, default)

    def __getitem__(self, key):
        reads = self.ws._reads
        if reads is not None:
            reads.add((self.tag, key))
        return dict.__getitem__(self, key)


MAX_DISK_FILE = 4 * 1024 * 1024  # larger .st files on disk are not indexed (open ones always are)


class _Batch:
    def __init__(self, ws: 'Workspace'):
        self.ws = ws

    def __enter__(self) -> None:
        self.ws._batching += 1

    def __exit__(self, *exc) -> None:
        self.ws._batching -= 1
        if not self.ws._batching and self.ws._deferred:
            self.ws._reindex()


# --------------------------------------------------------------------------- workspace


class Workspace:
    def __init__(self, root: str | None, image: Image):
        self.root = root
        self.image = image
        self._reads: set | None = None  # see _Tracked
        self.files: dict[str, SourceFile] = _Tracked(self, 'f')
        self.gen = 0  # bumped whenever some file's interface() changes
        self._batching = 0
        self._deferred = False
        self._reindex()

    # -- files -------------------------------------------------------------------
    def set_text(self, path: str, text: str, mtime: float = 0.0) -> bool:
        sf = self.files.get(path)
        if sf is not None and sf.text == text:
            sf.mtime = mtime or sf.mtime
            return False
        version = sf.version + 1 if sf else 0
        new = SourceFile(path, text, parse_tonel(text), version, mtime)
        new.iface = interface(new.tonel)
        self.files[path] = new
        if self._batching:
            self._deferred = True
        elif sf is not None and sf.iface == new.iface:
            self._refresh(sf, new)
        else:
            self._reindex()
        return True

    def remove(self, path: str) -> bool:
        if self.files.pop(path, None) is not None:
            if self._batching:
                self._deferred = True
            else:
                self._reindex()
            return True
        return False

    def batch(self) -> _Batch:
        """`with ws.batch(): ...` re-indexes once after several set_text/remove calls."""
        return _Batch(self)

    def in_root(self, path: str) -> bool:
        return bool(self.root) and path.startswith(self.root.rstrip(os.sep) + os.sep)

    def disk_files(self) -> dict[str, float]:
        """path -> mtime of every indexable .st file under the root."""
        out: dict[str, float] = {}
        if not self.root:
            return out
        todo = [self.root]
        while todo:
            try:
                it = os.scandir(todo.pop())
            except OSError:
                continue
            with it:
                for e in it:
                    try:
                        if e.is_dir():
                            if not e.name.startswith('.') and e.name != 'node_modules':
                                todo.append(e.path)
                        elif e.name.endswith('.st'):
                            st = e.stat()
                            if st.st_size <= MAX_DISK_FILE:
                                out[e.path] = st.st_mtime
                    except OSError:
                        continue
        return out

    def disk_paths(self) -> list[str]:
        return list(self.disk_files())

    def read_disk(self, path: str, mtime: float | None = None) -> bool:
        """(Re)load one file from disk, or drop it if it is gone. True if anything changed."""
        try:
            if mtime is None:
                st = os.stat(path)
                if st.st_size > MAX_DISK_FILE:
                    return self.remove(path)
                mtime = st.st_mtime
            sf = self.files.get(path)
            if sf is not None and sf.mtime == mtime:
                return False
            with open(path, encoding='utf-8', errors='replace') as fh:
                text = fh.read()
        except OSError:
            return self.remove(path)
        return self.set_text(path, text, mtime)

    def scan_disk(self, skip: set[str]) -> list[str]:
        """Re-read changed/new/deleted files (except those open in the editor)."""
        changed = []
        disk = self.disk_files()
        with self.batch():
            for p, mtime in sorted(disk.items()):
                if p not in skip and self.read_disk(p, mtime):
                    changed.append(p)
            for p in list(self.files):
                if p not in disk and p not in skip and self.in_root(p):
                    self.remove(p)
                    changed.append(p)
        return changed

    # -- index -------------------------------------------------------------------
    def _refresh(self, old: SourceFile, new: SourceFile) -> None:
        """`new` replaces `old` and has the same interface(): swap in its MethodDef and
        ClassDef objects (offsets moved) without invalidating other files' analyses."""
        path = new.path
        swap = {id(a): b for a, b in zip(old.tonel.methods, new.tonel.methods)}
        for m in new.tonel.methods:
            side = 'class' if m.class_side else 'instance'
            for lst in (self.methods[(m.class_name, side)][m.selector], self.implementors[m.selector]):
                for i, (om, p) in enumerate(lst):
                    if p == path and id(om) in swap:
                        lst[i] = (swap[id(om)], p)
        d = new.tonel.definition
        if d is not None and d.name:
            hit = self.ws_classes.get(d.name)
            if hit is not None and hit[1] == path:
                self.ws_classes[d.name] = (d, path)
            self._info.pop(d.name, None)
        keys = {('f', path)}
        for m in new.tonel.methods:
            keys.add(('m', (m.class_name, 'class' if m.class_side else 'instance')))
            keys.add(('i', m.selector))
        for sf in self.files.values():
            if sf.deps and sf is not new and not keys.isdisjoint(sf.deps):
                sf.dep_version += 1

    def _reindex(self) -> None:
        self.gen += 1
        self._deferred = False
        self._responds: dict[tuple[str, str, str], bool | None] = {}
        self._sels: dict[tuple[str, str], frozenset[str]] = {}
        self._stale_cat: dict[str, bool] = {}
        self.ws_classes: dict[str, tuple[ClassDef, str]] = {}
        self.packages: set[str] = set()
        self.methods: dict[tuple[str, str], dict[str, list[tuple[MethodDef, str]]]] = _Tracked(self, 'm')
        self.implementors: dict[str, list[tuple[MethodDef, str]]] = _Tracked(self, 'i')
        self.subclasses: dict[str, list[str]] = {}
        for path, sf in self.files.items():
            d = sf.tonel.definition
            if d is not None and d.name:
                if d.kind in ('Class', 'Trait'):
                    self.ws_classes.setdefault(d.name, (d, path))
                elif d.kind == 'Package':
                    self.packages.add(d.name)
            for m in sf.tonel.methods:
                side = 'class' if m.class_side else 'instance'
                self.methods.setdefault((m.class_name, side), {}).setdefault(m.selector, []).append((m, path))
                self.implementors.setdefault(m.selector, []).append((m, path))
        for name, (d, _) in self.ws_classes.items():
            if d.superclass:
                self.subclasses.setdefault(d.superclass, []).append(name)
        self._info: dict[str, ClassInfo | None] = {}
        self._fields: dict[tuple[str, str], tuple[dict, bool]] = {}
        self._names: list[str] | None = None

    def _stale(self, c: ImgClass) -> bool:
        """Image classes belonging to this project's packages are outdated copies."""
        cat = c.category
        hit = self._stale_cat.get(cat)
        if hit is None:
            hit = self._stale_cat[cat] = any(cat == p or cat.startswith(p + '-') for p in self.packages)
        return hit

    def class_info(self, name: str) -> ClassInfo | None:
        if name in self._info:
            return self._info[name]
        info = None
        ws = self.ws_classes.get(name)
        if ws is not None:
            d, path = ws
            info = ClassInfo(d.name, d.superclass, [v.name for v in d.inst_vars],
                             [v.name for v in d.class_vars], [v.name for v in d.class_inst_vars],
                             d.category or '', (d.comment or '').strip(), 'workspace', d, path,
                             d.kind == 'Trait')
        else:
            c = self.image.classes.get(name)
            if c is not None and not self._stale(c):
                info = ClassInfo(c.name, c.superclass, c.ivars, c.cvars, c.civars, c.category,
                                 c.comment, 'image')
            elif not self.image.loaded and name in FALLBACK_GLOBALS:
                info = None  # known to exist, but nothing known about it
        self._info[name] = info
        return info

    def class_names(self) -> list[str]:
        if self._names is None:
            names = set(self.ws_classes)
            names |= {n for n, c in self.image.classes.items() if not self._stale(c)}
            if not self.image.loaded:
                names |= FALLBACK_GLOBALS
            self._names = sorted(names)
        return self._names

    def global_kind(self, name: str) -> str | None:
        if self.class_info(name) is not None:
            return 'class'
        if name in self.image.globals:
            return 'global'
        if not self.image.loaded and name in FALLBACK_GLOBALS:
            return 'class'
        return None

    def chain(self, name: str) -> tuple[list[ClassInfo], bool]:
        """Class and superclasses. `complete` is False if some superclass is unknown."""
        out: list[ClassInfo] = []
        seen = set()
        cur: str | None = name
        while cur is not None:
            if cur in seen:
                return out, False
            seen.add(cur)
            ci = self.class_info(cur)
            if ci is None:
                return out, False
            out.append(ci)
            cur = ci.superclass
        return out, True

    def selectors_of(self, name: str, side: str) -> frozenset[str]:
        key = (name, side)
        sels = self._sels.get(key)
        if sels is None:
            s = set(self.methods.get(key, {}))
            if name not in self.ws_classes:
                c = self.image.classes.get(name)
                if c is not None and not self._stale(c):
                    s |= c.isel if side == 'instance' else c.ksel
            sels = self._sels[key] = frozenset(s)
        return sels

    def responds(self, name: str, side: str, selector: str) -> bool | None:
        """True/False if known, None if it can't be decided (unknown superclass, DNU proxy...)."""
        key = (name, side, selector)
        if key in self._responds:
            return self._responds[key]
        r = self._responds[key] = self._responds_uncached(name, side, selector)
        return r

    def _responds_uncached(self, name: str, side: str, selector: str) -> bool | None:
        chain, complete = self.chain(name)
        for ci in chain:
            if ci.is_trait:
                return None
            sels = self.selectors_of(ci.name, side)
            if selector in sels:
                return True
            if 'doesNotUnderstand:' in sels and ci.name not in ('Object', 'ProtoObject'):
                return None
        if not complete:
            return None
        if side == 'class':
            if not self.image.loaded:
                return None
            return self.responds('Class', 'instance', selector)
        return False

    def chain_selectors(self, name: str, side: str) -> dict[str, str]:
        """selector -> implementing class, nearest first."""
        out: dict[str, str] = {}
        chain, _ = self.chain(name)
        for ci in chain:
            for s in self.selectors_of(ci.name, side):
                out.setdefault(s, f'{ci.name} class' if side == 'class' else ci.name)
        if side == 'class' and self.image.loaded:
            for s, owner in self.chain_selectors('Class', 'instance').items():
                out.setdefault(s, owner)
        return out

    def fields(self, name: str, side: str) -> tuple[dict[str, tuple[str, str]], bool]:
        """Visible instance/class(-instance)/class variables: name -> (kind, owner)."""
        key = (name, side)
        if key in self._fields:
            return self._fields[key]
        out: dict[str, tuple[str, str]] = {}
        chain, complete = self.chain(name)
        for ci in chain:
            if ci.is_trait:
                complete = False
            for v in (ci.ivars if side == 'instance' else ci.civars):
                out.setdefault(v, ('ivar' if side == 'instance' else 'civar', ci.name))
            for v in ci.cvars:
                out.setdefault(v, ('cvar', ci.name))
        if side == 'class':
            if self.image.loaded:
                for ci in self.chain('Class')[0]:
                    for v in ci.ivars:
                        out.setdefault(v, ('ivar', ci.name))
            else:
                complete = False
        self._fields[key] = (out, complete)
        return out, complete

    def implemented_anywhere(self, selector: str) -> bool:
        return selector in self.implementors or selector in self.image.selectors

    def implemented_in_subclass(self, name: str, side: str, selector: str) -> bool:
        todo = list(self.subclasses.get(name, []))
        seen = set()
        while todo:
            c = todo.pop()
            if c in seen:
                continue
            seen.add(c)
            if selector in self.methods.get((c, side), {}):
                return True
            todo.extend(self.subclasses.get(c, []))
        return False

    def all_subclasses(self, name: str) -> tuple[list[str], list[str]]:
        """(workspace, image-only) subclasses of `name`, transitively. Image classes that
        the workspace redefines (or that are stale copies of project packages) are skipped."""
        memo = self.__dict__.get('_subs_memo')
        if memo is None or memo[0] != self.gen:
            memo = self.__dict__['_subs_memo'] = (self.gen, {})
        hit = memo[1].get(name)
        if hit is None:
            hit = memo[1][name] = self._all_subclasses(name)
        return hit

    def _all_subclasses(self, name: str) -> tuple[list[str], list[str]]:
        ws_out: list[str] = []
        img_out: list[str] = []
        todo = [name]
        seen = {name}
        while todo:
            c = todo.pop()
            subs = list(self.subclasses.get(c, []))
            subs += [s for s in self.image.subclasses_of(c)
                     if s not in self.ws_classes and not self._stale(self.image.classes[s])]
            for s in subs:
                if s in seen:
                    continue
                seen.add(s)
                (ws_out if s in self.ws_classes else img_out).append(s)
                todo.append(s)
        return ws_out, img_out

    def implemented_below(self, name: str, side: str, selector: str) -> bool:
        """Is `selector` implemented by some (workspace or image) subclass of `name`?"""
        ws_subs, img_subs = self.all_subclasses(name)
        if any(selector in self.methods.get((c, side), ()) for c in ws_subs):
            return True
        img = self.image.classes
        return any(selector in (img[c].isel if side == 'instance' else img[c].ksel) for c in img_subs)

    def lookup_method(self, name: str, side: str, selector: str) -> tuple[MethodDef, str] | None:
        """Nearest workspace implementation along the superclass chain."""
        for ci in self.chain(name)[0]:
            impls = self.methods.get((ci.name, side), {}).get(selector)
            if impls:
                return impls[0]
        return None

    def similar_selectors(self, selector: str, pool) -> list[str]:
        colons = selector.count(':')
        n = len(selector)
        cands = [s for s in pool if s.count(':') == colons and abs(len(s) - n) <= 4 and s != selector]
        return difflib.get_close_matches(selector, cands, n=3, cutoff=0.7)

    # -- analysis ------------------------------------------------------------------
    def analysis_stamp(self, path: str) -> tuple:
        """Changes whenever analysis(path) may give a different result."""
        sf = dict.__getitem__(self.files, path)
        return sf, sf.dep_version, self.gen

    def analysis(self, path: str) -> Analysis:
        sf = dict.__getitem__(self.files, path)
        key = (sf.version, sf.dep_version, self.gen, self.image.loaded)
        if sf.analysis is None or sf.analysis_key != key:
            outer, self._reads = self._reads, set()
            try:
                sf.analysis = Checker(self, sf).run()
            finally:
                reads, self._reads = self._reads, outer
            sf.deps = reads
            sf.analysis_key = key
        return sf.analysis


# --------------------------------------------------------------------------- checker


class Checker:
    def __init__(self, ws: Workspace, sf: SourceFile):
        self.ws = ws
        self.sf = sf
        self.diags: list[Diag] = list(sf.tonel.diags)
        self.occs: list[Occ] = []
        self.scopes: list[Scope] = []
        self.local_types: dict[int, tuple[str, str]] = {}  # temp decl offset -> (class, origin)
        self._field_types: dict[str, tuple[str, str] | None] = {}
        self._assigns: dict[int, tuple[dict, dict]] = {}
        self._method_text: dict[int, str] = {}
        self.first_read: dict[Binding, Var] = {}

    def diag(self, start, end, severity, message, code='', data=None, unnecessary=False):
        self.diags.append(Diag(start, max(end, start + 1), severity, message, code, data, unnecessary))

    def run(self) -> Analysis:
        t = self.sf.tonel
        d = t.definition
        if d is not None:
            self.check_definition(d)
        seen: dict[tuple[str, bool], MethodDef] = {}
        for m in t.methods:
            if d is not None and d.kind in ('Class', 'Trait', 'Extension') and d.name \
                    and m.class_name != d.name:
                self.diag(*m.class_name_span, ERROR,
                          f'Method is defined for {m.class_name}, but this file defines {d.name}',
                          'wrong-class')
            key = (m.selector, m.class_side)
            if key in seen:
                self.diag(m.selector_parts[0][0], m.selector_parts[-1][1], WARNING,
                          f'#{m.selector} is defined twice in this file; only the last one survives',
                          'duplicate-method')
            seen[key] = m
            self.check_method(m)
        if d is not None and d.kind == 'Class' and d.name:
            self.check_unused_fields(d)
        return Analysis(self.diags, self.occs, self.scopes)

    # -- class definition --------------------------------------------------------
    def check_definition(self, d: ClassDef) -> None:
        ws = self.ws
        if d.name:
            self.occs.append(Occ(*d.name_span, 'class', d.name, decl=True))
        base = os.path.basename(self.sf.path)
        if d.kind == 'Package' or not d.name:
            return
        expected = {'Class': '.class.st', 'Trait': '.trait.st', 'Extension': '.extension.st'}[d.kind]
        if base.endswith(expected) and base[:-len(expected)] != d.name:
            self.diag(*d.name_span, WARNING,
                      f'{d.kind} {d.name} is in {base}; Tonel expects {d.name}{expected}', 'file-name')
        if d.kind == 'Extension':
            if ws.global_kind(d.name) != 'class' and (ws.image.loaded or d.name not in ws.ws_classes):
                self.diag(*d.name_span, ERROR if ws.image.loaded else INFO,
                          f'Extension of unknown class {d.name}', 'unknown-class')
            return
        if d.superclass and d.superclass_span:
            self.occs.append(Occ(*d.superclass_span, 'class', d.superclass))
            if ws.class_info(d.superclass) is None:
                if d.superclass in ws.image.globals or (not ws.image.loaded and d.superclass in FALLBACK_GLOBALS):
                    pass
                else:
                    msg = f'Unknown superclass {d.superclass}'
                    sugg = difflib.get_close_matches(d.superclass, ws.class_names(), 3, 0.75)
                    if sugg:
                        msg += f'. Did you mean {", ".join(sugg)}?'
                    self.diag(*d.superclass_span, ERROR if ws.image.loaded else INFO, msg,
                              'unknown-class', {'suggest': sugg, 'range': list(d.superclass_span)})
            chain, _ = ws.chain(d.superclass)
            if any(ci.name == d.name for ci in chain):
                self.diag(*d.superclass_span, ERROR, 'Circular superclass chain', 'cycle')
            inherited: dict[str, str] = {}
            for ci in chain:
                for v in ci.ivars:
                    inherited.setdefault(v, ci.name)
            inherited_c: dict[str, str] = {}
            for ci in chain:
                for v in ci.civars:
                    inherited_c.setdefault(v, ci.name)
        else:
            inherited, inherited_c = {}, {}
        for decls, inh, what in ((d.inst_vars, inherited, 'Instance variable'),
                                 (d.class_inst_vars, inherited_c, 'Class-instance variable')):
            seen = set()
            for v in decls:
                self.occs.append(Occ(v.start, v.end, 'field', v.name, owner=d.name, decl=True,
                                     side='instance' if what.startswith('Inst') else 'class'))
                if not _is_identifier(v.name):
                    self.diag(v.start, v.end, ERROR, f"'{v.name}' is not a valid variable name", 'bad-name')
                elif v.name in PSEUDO:
                    self.diag(v.start, v.end, ERROR, f"'{v.name}' is a reserved name", 'bad-name')
                if v.name in seen:
                    self.diag(v.start, v.end, ERROR, f'{what} {v.name} is declared twice', 'duplicate-var')
                seen.add(v.name)
                if v.name in inh:
                    self.diag(v.start, v.end, ERROR,
                              f'{what} {v.name} is already defined in superclass {inh[v.name]}',
                              'duplicate-var')
        seen = set()
        for v in d.class_vars:
            self.occs.append(Occ(v.start, v.end, 'field', v.name, owner=d.name, decl=True))
            if not _is_identifier(v.name):
                self.diag(v.start, v.end, ERROR, f"'{v.name}' is not a valid variable name", 'bad-name')
            elif not v.name[0].isupper():
                self.diag(v.start, v.end, ERROR,
                          f"Class variable '{v.name}' must be capitalized "
                          f"('{v.name[0].upper() + v.name[1:]}'): Squeak raises an error "
                          f"while loading this class", 'class-var-case',
                          {'rename_to': v.name[0].upper() + v.name[1:]})
            if v.name in seen:
                self.diag(v.start, v.end, ERROR, f'Class variable {v.name} is declared twice', 'duplicate-var')
            seen.add(v.name)

    # -- methods -----------------------------------------------------------------
    def check_method(self, m: MethodDef) -> None:
        ws = self.ws
        side = 'class' if m.class_side else 'instance'
        self.side = side
        self.cls = m.class_name
        self.method = m
        self.fields, self.fields_complete = ws.fields(m.class_name, side)
        for part in m.selector_parts:
            self.occs.append(Occ(*part, 'selector', m.selector, owner=m.class_name, side=side,
                                 decl=True, method=m))
        self.occs.append(Occ(*m.class_name_span, 'class', m.class_name))
        if m.body is None:
            return
        scope = Scope(m.body_open, m.body_end, {}, None, m)
        self.scopes.append(scope)
        self.broken = any(d.severity == ERROR and m.body_open <= d.start < m.body_end
                          for d in self.sf.tonel.diags)
        self.pragma_temps = {t.start for t in m.body.pragma_temps}  # set by the VM
        self.local_types = self.infer_local_types(m)
        for a in m.args:
            self.declare(scope, a, 'arg')
        for t in m.body.temps + m.body.pragma_temps:
            self.declare(scope, t, 'temp')
        for st in m.body.statements:
            self.walk(st, scope)
        self.check_unreachable(m.body.statements, m.body_end - 1)
        self.check_nil_reads(m, scope)
        self.close_scope(scope)

    def declare(self, scope: Scope, d: Decl, kind: str) -> None:
        if d.name in PSEUDO:
            self.diag(d.start, d.end, ERROR, f"'{d.name}' is a reserved name", 'bad-name')
            return
        if d.name in scope.bindings:
            self.diag(d.start, d.end, ERROR, f"'{d.name}' is declared twice", 'duplicate-var')
        elif scope.parent is not None and scope.parent.lookup(d.name):
            self.diag(d.start, d.end, WARNING, f"'{d.name}' shadows an outer variable of the same name",
                      'shadow')
        elif d.name in self.fields:
            kind_, owner = self.fields[d.name]
            what = {'ivar': 'instance variable', 'civar': 'class-instance variable',
                    'cvar': 'class variable'}[kind_]
            self.diag(d.start, d.end, WARNING, f"'{d.name}' shadows the {what} of {owner}", 'shadow')
        b = Binding(d.name, kind, d.start, d.end)
        scope.bindings[d.name] = b
        self.occs.append(Occ(d.start, d.end, 'local', d.name, binding=b, decl=True))

    def close_scope(self, scope: Scope) -> None:
        for b in scope.bindings.values():
            if b.kind != 'temp':
                continue
            if b.reads == 0 and b.writes == 0:
                self.diag(b.start, b.end, WARNING, f"Unused temporary variable '{b.name}'",
                          'unused-temp', {'name': b.name, 'start': b.start, 'end': b.end},
                          unnecessary=True)
            elif b.reads == 0:
                self.diag(b.start, b.end, HINT, f"'{b.name}' is assigned but never read",
                          'unread-temp')
            elif b.writes == 0 and b.start not in self.pragma_temps and not self.broken:
                use = self.first_read.get(b)
                if use is not None:
                    self.diag(use.start, use.end, WARNING,
                              f"'{b.name}' is never assigned, so it is always nil here",
                              'unassigned-temp', {'name': b.name, 'decl': [b.start, b.end]})

    def walk(self, node: Node, scope: Scope) -> None:
        if isinstance(node, Var):
            self.ref(node, scope, write=False)
            if node.name in ('True', 'False') and scope.lookup(node.name) is None:
                lower = node.name.lower()
                self.diag(node.start, node.end, WARNING,
                          f'{node.name} is the class, not the boolean; did you mean {lower}?',
                          'bool-class', {'suggest': [lower], 'range': [node.start, node.end]})
        elif isinstance(node, Send):
            if isinstance(node.receiver, Var):
                self.ref(node.receiver, scope, write=False)  # `True foo` is fine
            elif not isinstance(node.receiver, CascadeRef):
                self.walk(node.receiver, scope)
            for a in node.args:
                self.walk(a, scope)
            self.check_send(node, scope)
        elif isinstance(node, Assign):
            self.ref(node.target, scope, write=True)
            self.walk(node.value, scope)
        elif isinstance(node, Cascade):
            self.walk(node.receiver, scope)
            for s in node.sends:
                self.walk(s, scope)
        elif isinstance(node, Block):
            inner = Scope(node.start, node.end, {}, scope, scope.method)
            self.scopes.append(inner)
            for p in node.params:
                self.declare(inner, p, 'blockarg')
            for t in node.temps:
                self.declare(inner, t, 'temp')
            for st in node.body:
                self.walk(st, inner)
            self.check_unreachable(node.body, node.end - 1)
            self.close_scope(inner)
        elif isinstance(node, Return):
            self.walk(node.value, scope)
        elif isinstance(node, Brace):
            for it in node.items:
                self.walk(it, scope)
        elif isinstance(node, Lit):
            if node.kind == 'symbol' and node.value:
                self.occs.append(Occ(node.start, node.end, 'symbol', node.value))

    def ref(self, var: Var, scope: Scope, write: bool) -> None:
        name = var.name
        ws = self.ws
        if name in PSEUDO:
            if write:
                self.diag(var.start, var.end, ERROR, f"Cannot assign to '{name}'", 'assign-pseudo')
            self.occs.append(Occ(var.start, var.end, 'pseudo', name))
            return
        b = scope.lookup(name)
        if b is not None:
            if write:
                b.writes += 1
                if b.kind in ('arg', 'blockarg'):
                    self.diag(var.start, var.end, ERROR, f"Cannot assign to argument '{name}'",
                              'assign-arg')
            else:
                b.reads += 1
                if b not in self.first_read:
                    self.first_read[b] = var
            self.occs.append(Occ(var.start, var.end, 'local', name, binding=b))
            return
        f = self.fields.get(name)
        if f is not None:
            self.occs.append(Occ(var.start, var.end, 'field', name, owner=f[1],
                                 side='class' if f[0] == 'civar' else 'instance'))
            return
        g = ws.global_kind(name)
        if g is not None:
            if write and g == 'class':
                self.diag(var.start, var.end, WARNING, f'Assignment to class {name}', 'assign-class')
            self.occs.append(Occ(var.start, var.end, 'class' if g == 'class' else 'global', name))
            return
        for pool in self.pools() if name[:1].isupper() else ():
            pci = ws.class_info(pool)
            if pci is not None and name in pci.cvars:  # a pool defined in the workspace
                self.occs.append(Occ(var.start, var.end, 'field', name, owner=pool))
                return
        self.occs.append(Occ(var.start, var.end, 'undeclared', name))
        visible = set(self.fields) | {n for s in _chain(scope) for n in s.bindings}
        if name[:1].isupper():
            sugg = difflib.get_close_matches(name, ws.class_names(), 3, 0.75)
            msg = f"Undeclared variable '{name}': no such class or global"
            msg += ' in the workspace or image' if ws.image.loaded else ' in the workspace (no image dump loaded)'
            sev = ERROR if ws.image.loaded else INFO
            pools = self.pools()
            if pools:
                msg += f' (unless pool {", ".join(pools)} defines it)'
                sev = INFO
        else:
            sugg = difflib.get_close_matches(name, sorted(visible), 3, 0.7)
            if self.fields_complete:
                msg, sev = f"Undeclared variable '{name}'", ERROR
            else:
                msg, sev = (f"Undeclared variable '{name}' (unless an unknown superclass "
                            f"defines it)", WARNING)
        if sugg:
            msg += f'. Did you mean {", ".join(sugg)}?'
        self.diag(var.start, var.end, sev, msg, 'undeclared',
                  {'name': name, 'class': self.cls, 'side': self.side, 'suggest': sugg,
                   'range': [var.start, var.end], 'method_open': self.method.body_open})

    # -- message sends -------------------------------------------------------------
    def literal_class(self, node: Node) -> str | None:
        """Class of a literal (or block / brace array / true false nil)."""
        cls = None
        if isinstance(node, Lit):
            cls = {'string': 'ByteString', 'symbol': 'ByteSymbol', 'char': 'Character',
                   'array': 'Array', 'bytearray': 'ByteArray'}.get(node.kind)
            if node.kind == 'number':
                v = str(node.value).lstrip('-')
                if 'r' in v:
                    cls = 'Float' if '.' in v else 'Integer'
                elif 's' in v:
                    cls = 'ScaledDecimal'
                elif '.' in v or 'e' in v or 'd' in v or 'q' in v:
                    cls = 'Float'
                else:
                    cls = 'SmallInteger'
        elif isinstance(node, Var) and node.name in ('true', 'false', 'nil'):
            cls = {'true': 'True', 'false': 'False', 'nil': 'UndefinedObject'}[node.name]
        elif isinstance(node, Block):
            cls = next((c for c in ('FullBlockClosure', 'BlockClosure')
                        if self.ws.class_info(c) is not None), None)
        elif isinstance(node, Brace):
            cls = 'Array'
        return cls if cls and self.ws.class_info(cls) is not None else None

    def plain_new(self, cls: str, sel: str) -> bool:
        """Does `cls new` answer an instance of cls? Not if a workspace override of #new
        answers something else (a singleton of another class, a factory...)."""
        hit = self.ws.lookup_method(cls, 'class', sel)
        if hit is None:
            return True
        m = hit[0]
        if m.body is None:
            return False
        # every `^ expr` must be a message chain starting at self/super (`^ super new init`)
        returns = [n for n in _walk(m.body.statements) if isinstance(n, Return)]
        return bool(returns) and all(_root(r.value) in ('self', 'super') for r in returns)

    def static_type(self, node: Node) -> tuple[str, str] | None:
        """(class, how) of what an expression certainly answers, with no flow analysis:
        literals and `Foo new`. how is 'literal' or 'new'."""
        while isinstance(node, Assign):
            node = node.value
        cls = self.literal_class(node)
        if cls is not None:
            return cls, 'literal'
        if isinstance(node, Send) and node.selector in NEW_SELECTORS and isinstance(node.receiver, Var):
            n = node.receiver.name
            if n == 'self' and self.side == 'class' and self.plain_new(self.cls, node.selector):
                return self.cls, 'new'
            if n[:1].isupper() and n not in self.fields and self.ws.class_info(n) is not None \
                    and self.plain_new(n, node.selector):
                return n, 'new'
        return None

    def assigns_of(self, m: MethodDef) -> tuple[dict, dict]:
        return _memo(self.ws, 'assigns', m, _collect_assigns)

    def unify(self, assigns: list[tuple[Assign, str, MethodDef]]) -> tuple[str, str] | None:
        """The one class all (non-nil) assignments agree on, with the first one as origin."""
        found = None
        for a, text, m in assigns:
            v = a.value
            while isinstance(v, Assign):
                v = v.value
            if isinstance(v, Var) and v.name == 'nil':
                continue
            t = self.static_type(v)
            if t is None:
                return None
            if found is None:
                src = ' '.join(text[a.start:a.end].split())
                if len(src) > 40:
                    src = src[:37] + '...'
                src = f'`{src}`'
                if m is not self.method:
                    src += f' in #{m.selector}'
                found = (t[0], src)
            elif found[0] != t[0]:
                return None
        return found

    def infer_local_types(self, m: MethodDef) -> dict[int, tuple[str, str]]:
        out = {}
        text = self.sf.text
        if m.body is None or any(isinstance(n, Send) and n.selector in CLASS_CHANGERS
                                 for n in _walk(m.body.statements)):
            return out
        for key, assigns in self.assigns_of(m)[0].items():
            t = self.unify([(a, text, m) for a in assigns])
            if t is not None:
                out[key] = t
        return out

    def reflective(self) -> bool:
        """Does any workspace code set instance variables reflectively?"""
        r = getattr(self, '_reflective', None)
        if r is None:
            r = self._reflective = any(_text_flags(self.ws, sf)[0] for sf in self.ws.files.values())
        return r

    def field_type(self, name: str) -> tuple[str, str] | None:
        """Type of an instance variable that every method of its (workspace) class and
        subclasses only ever assigns the same kind of literal / `Foo new` to."""
        key = (self.cls, self.side, name)
        if key in self._field_types:
            return self._field_types[key]
        self._field_types[key] = None
        ws = self.ws
        f = self.fields.get(name)
        if f is None or f[0] not in ('ivar', 'civar') or f[1] not in ws.ws_classes or self.reflective():
            return None
        owner = f[1]
        side = 'instance' if f[0] == 'ivar' else 'class'
        ws_subs, img_subs = ws.all_subclasses(owner)
        if img_subs:
            return None
        assigns = []
        for c in [owner] + ws_subs:
            for impls in ws.methods.get((c, side), {}).values():
                for m, path in impls:
                    sf = ws.files.get(path)
                    if sf is not None:
                        assigns += [(a, sf.text, m) for a in self.assigns_of(m)[1].get(name, ())]
        t = self.unify(assigns)
        self._field_types[key] = t
        return t

    def var_type(self, node: Node, scope: Scope) -> tuple[str, str] | None:
        """Inferred (class, origin) of a temp or instance variable."""
        if isinstance(node, CascadeRef):
            node = node.target
        if not isinstance(node, Var):
            return None
        b = scope.lookup(node.name)
        if b is not None:
            return self.local_types.get(b.start) if b.kind == 'temp' else None
        if node.name in self.fields:
            return self.field_type(node.name)
        return None

    def receiver_type(self, node: Node, scope: Scope) -> tuple[str, str, str] | None:
        ws = self.ws
        if isinstance(node, CascadeRef):
            node = node.target
        if isinstance(node, Var):
            n = node.name
            if n == 'self':
                return (self.cls, self.side, 'self')
            if n == 'super':
                ci = ws.class_info(self.cls)
                if ci is not None and ci.superclass:
                    return (ci.superclass, self.side, 'super')
                return None
            if n in ('true', 'false', 'nil'):
                cls = self.literal_class(node)
                return (cls, 'instance', 'literal') if cls else None
            if scope.lookup(n) is not None or n in self.fields:
                t = self.var_type(node, scope)
                return (t[0], 'instance', 'inferred') if t else None
            if ws.class_info(n) is not None:
                return (n, 'class', 'class')
            return None
        if isinstance(node, (Lit, Block, Brace)):
            cls = self.literal_class(node)
            return (cls, 'instance', 'literal') if cls else None
        if isinstance(node, Send) and node.selector in NEW_SELECTORS:
            r = self.receiver_type(node.receiver, scope)
            if r is not None and r[1] == 'class' and r[2] in ('class', 'self') \
                    and self.plain_new(r[0], node.selector):
                return (r[0], 'instance', 'new')
        return None

    def check_send(self, send: Send, scope: Scope) -> None:
        ws = self.ws
        sel = send.selector
        rtype = self.receiver_type(send.receiver, scope)
        for part in send.parts:
            self.occs.append(Occ(*part, 'selector', sel, recv=rtype,
                                 side=rtype[1] if rtype else 'instance'))
        if not (ws.image.loaded or ws.implementors):
            return
        responds = ws.responds(rtype[0], rtype[1], sel) if rtype else None
        anywhere = ws.implemented_anywhere(sel)
        first = send.parts[0]
        if responds is False or (not anywhere and ws.image.loaded):
            if not send.args and self.check_var_as_selector(send, scope):
                return
            # keyword messages that only make sense split up: `a foo: B bar: c`
            split = self.precedence_split(send, scope, rtype) if not anywhere else None
            if split is not None:
                self.diag(first[0], send.parts[-1][1], WARNING,
                          f'This is a single #{sel} message. Keyword messages need parentheses '
                          f'when nested: did you mean {split[0]}?', 'precedence', {'wrap': split[1]})
                return
        if responds is False:
            cls, side, how = rtype  # type: ignore[misc]
            if how in ('self', 'new', 'inferred', 'literal') and ws.implemented_below(cls, side, sel):
                return  # template method implemented by subclasses, or `new` answering a subclass
            if how == 'inferred' and ws.responds('UndefinedObject', 'instance', sel):
                return  # the variable may still be nil
            self.report_dnu(send, scope, rtype)
        elif not anywhere and ws.image.loaded:
            pool = set(ws.implementors) | ws.image.selectors
            sugg = ws.similar_selectors(sel, pool)
            msg = f'No method #{sel} exists anywhere (workspace or image)'
            if sugg:
                msg += f'. Did you mean {", ".join("#" + s for s in sugg)}?'
            self.diag(*first, WARNING, msg, 'unknown-selector',
                      {'suggest_selector': sugg, 'parts': send.parts, 'selector': sel})

    def report_dnu(self, send: Send, scope: Scope, rtype: tuple[str, str, str]) -> None:
        ws = self.ws
        sel = send.selector
        cls, side, how = rtype
        label = f'{cls} class' if side == 'class' else cls
        recv = send.receiver.target if isinstance(send.receiver, CascadeRef) else send.receiver
        if how in ('self', 'super'):
            who = f'{how} ({label})'
        elif how == 'class':
            who = f'{cls} class'
        elif isinstance(recv, Var) and how == 'literal':
            who = recv.name
        elif how == 'inferred':
            who = f'{_article(cls)} {cls} (from {self.var_type(recv, scope)[1]})'
        else:
            who = f'{_article(cls)} {cls}'
        msg = f'{who} does not understand #{sel}'
        data: dict = {'suggest_selector': [], 'parts': send.parts, 'selector': sel}
        plain = not isinstance(send.receiver, CascadeRef)
        hints = []
        example = sel if ':' not in sel else _keywords(sel)[0] + ' ...'
        # class side vs instance side mix-ups
        if how in ('self', 'class') and side == 'class' and ws.responds(cls, 'instance', sel):
            r = 'self' if how == 'self' else cls
            hints.append(f'#{sel} is an instance-side method of {cls}: did you mean `{r} new {example}`?')
            if plain:
                data['insert'] = {'at': recv.end, 'text': ' new', 'title': f'Change to `{r} new {example}`'}
        elif how == 'self' and side == 'instance':
            owner = next((ci.name for ci in ws.chain(cls)[0]
                          if sel in ws.selectors_of(ci.name, 'class')), None)
            if owner is not None:
                hints.append(f'#{sel} is a class-side method of {owner}: did you mean '
                             f'`self class {example}`?')
                if plain:
                    data['insert'] = {'at': recv.end, 'text': ' class',
                                      'title': f'Change to `self class {example}`'}
        # `a foo: b bar: c` where `a foo: (b bar: c)` was meant
        split = self.precedence_split(send, scope, rtype) if len(send.parts) > 1 else None
        if split is not None:
            hints.append(f'Keyword messages need parentheses when nested: did you mean {split[0]}?')
            data['wrap'] = split[1]
        # a class from the image where a workspace class was meant (`ResourceManager new`)
        if how in ('new', 'class', 'inferred', 'literal') and cls not in ws.ws_classes:
            impl = sorted({m.class_name for m, _ in ws.implementors.get(sel, [])
                           if m.class_side == (side == 'class')})
            if impl:
                ci = ws.class_info(cls)
                where = f' (category {ci.category})' if ci is not None and ci.category else ''
                more = f' and {len(impl) - 3} more' if len(impl) > 3 else ''
                hints.append(f'{cls} is an image class{where}; #{sel} is implemented by '
                             f'{", ".join(impl[:3])}{more} in this project')
                var = recv.receiver if how == 'new' and isinstance(recv, Send) else recv
                if how in ('new', 'class') and isinstance(var, Var) and var.name == cls:
                    cands = [c for c in impl if cls.lower() in c.lower()
                             or difflib.SequenceMatcher(None, cls, c).ratio() >= 0.6]
                    if cands:
                        hints[-1] += f'. Did you mean {" or ".join(cands[:3])}?'
                        data['suggest_class'] = cands[:3]
                        data['class_range'] = [var.start, var.end]
        if not hints:
            sugg = ws.similar_selectors(sel, ws.chain_selectors(cls, side))
            if sugg:
                hints.append(f'Did you mean {", ".join("#" + s for s in sugg)}?')
                data['suggest_selector'] = sugg
        if hints:
            msg += '. ' + ' '.join(h[0].upper() + h[1:] if h[0].islower() else h for h in hints)
        # offer to create the method when the target class is ours
        if how in ('self', 'class', 'new', 'inferred') and cls in ws.ws_classes:
            data['create'] = {'class': cls, 'side': side, 'pattern': self.method_pattern(send, cls, side)}
        self.diag(*send.parts[0], WARNING, msg, 'dnu', data)

    def precedence_split(self, send: Send, scope: Scope, rtype) -> tuple[str, list[int]] | None:
        """For `a foo: b bar: c`, the plausible reading `a foo: (b bar: c)`: the receiver
        understands #foo: and b understands #bar:. Returns (description, wrap range)."""
        ws = self.ws
        kws = _keywords(send.selector)
        for i in range(1, len(kws)):
            outer, inner = ''.join(kws[:i]), ''.join(kws[i:])
            if not ws.implemented_anywhere(outer):
                continue
            if rtype is not None and ws.responds(rtype[0], rtype[1], outer) is False:
                continue
            arg = send.args[i - 1]
            class_arg = isinstance(arg, Var) and ws.class_info(arg.name) is not None \
                and scope.lookup(arg.name) is None
            if not class_arg:
                if not ws.implemented_anywhere(inner):
                    continue
                at = self.receiver_type(arg, scope)
                if at is not None and ws.responds(at[0], at[1], inner) is False:
                    continue
            inner_src = ' '.join(self.sf.text[arg.start:send.end].split())
            if len(inner_src) > 50:
                inner_src = inner_src[:47] + '...'
            desc = f'{"".join(k + " ... " for k in kws[:i]).strip()} ({inner_src})'
            return desc, [arg.start, send.end]
        return None

    def var_kind(self, name: str, scope: Scope) -> str | None:
        if name in PSEUDO:
            return 'a pseudo-variable'
        b = scope.lookup(name)
        if b is not None:
            return {'arg': 'an argument', 'temp': 'a temporary variable',
                    'blockarg': 'a block parameter'}[b.kind]
        f = self.fields.get(name)
        if f is not None:
            return {'ivar': 'an instance variable', 'civar': 'a class-instance variable',
                    'cvar': 'a class variable'}[f[0]]
        if name[:1].isupper():
            g = self.ws.global_kind(name)
            if g is not None:
                return f'a {g}'
        return None

    def check_var_as_selector(self, send: Send, scope: Scope) -> bool:
        """`x min self foo`, `a max b`: a variable name used as a unary message, most
        likely a missing ':' (or '.'). Reports instead of the unknown-selector warning."""
        sel = send.selector
        if not _is_identifier(sel):
            return False
        kind = self.var_kind(sel, scope)
        if kind is None:
            return False
        ws = self.ws
        prev = send.receiver
        part = send.parts[0]
        text = self.sf.text
        b = scope.lookup(sel)
        if isinstance(prev, Send) and len(prev.parts) == 1 and _is_identifier(prev.selector):
            kw = prev.selector + ':'
            prtype = self.receiver_type(prev.receiver, scope)
            ok = ws.responds(prtype[0], prtype[1], kw) if prtype else None
            if ok is True or (ok is None and ws.implemented_anywhere(kw)):
                ps = prev.parts[0]
                self.diags = [d for d in self.diags
                              if not (d.code in ('dnu', 'unknown-selector') and d.start == ps[0])]
                self.diag(ps[0], part[1], WARNING,
                          f"Missing ':' after #{prev.selector}? `{sel}` is {kind}, not a message",
                          'missing-colon', {'insert_at': ps[1], 'text': ':',
                                            'title': f"Insert ':' (send #{kw})"})
                if b is not None:
                    b.reads += 1  # meant as a read; don't also report it as unread
                return True
        newline = not isinstance(prev, CascadeRef) and '\n' in text[prev.end:part[0]]
        if not newline and kind not in ('a pseudo-variable', 'a class', 'a global'):
            return False  # could be a message answered via doesNotUnderstand: (`theme textColor`)
        if b is not None:
            b.reads += 1
        if newline:
            lx = Lexer(text, prev.start, [])  # after any ')' closing the previous statement
            at = prev.end
            while True:
                t = lx.next()
                if t.kind == 'eof' or t.start >= part[0]:
                    break
                at = t.end
            self.diag(*part, WARNING, f"Missing '.' before `{sel}`? It is {kind}, not a message",
                      'missing-period', {'insert_at': at, 'text': '.',
                                         'title': "Insert '.' (end the statement)"})
        else:
            self.diag(*part, WARNING, f'`{sel}` is {kind}, not a message: is a keyword or '
                      f'operator missing before it?', 'var-as-selector')
        return True

    def method_pattern(self, send: Send, cls: str, side: str) -> str:
        """Selector pattern for a new method, with argument names taken from the call site."""
        sel = send.selector
        if not send.args:
            return sel
        taken = set(self.ws.fields(cls, side)[0]) | set(PSEUDO)
        names: list[str] = []
        for a in send.args:
            n = self.arg_name(a)
            if n in taken:
                n = _article(n) + n[0].upper() + n[1:]
            base, k = n, 2
            while n in names:
                n, k = f'{base}{k}', k + 1
            names.append(n)
        if ':' not in sel:
            return f'{sel} {names[0]}'
        return ' '.join(f'{kw} {n}' for kw, n in zip(_keywords(sel), names))

    def arg_name(self, node: Node) -> str:
        if isinstance(node, CascadeRef):
            node = node.target
        while isinstance(node, Assign):
            node = node.target
        if isinstance(node, Var):
            n = node.name
            if n in ('true', 'false'):
                return 'aBoolean'
            if n == 'self':
                return _article(self.cls) + self.cls
            if n in PSEUDO:
                return 'anObject'
            return 'aClass' if n[:1].isupper() else n
        if isinstance(node, Lit):
            return {'string': 'aString', 'symbol': 'aSymbol', 'number': 'aNumber',
                    'char': 'aCharacter', 'array': 'anArray', 'bytearray': 'aByteArray'}.get(node.kind,
                                                                                         'anObject')
        if isinstance(node, Block):
            return 'aBlock'
        if isinstance(node, Brace):
            return 'anArray'
        if isinstance(node, Send):
            t = self.static_type(node)
            if t is not None:
                return _article(t[0]) + t[0]
            s = node.selector
            if s == '@':
                return 'aPoint'
            if s in ('+', '-', '*', '/', '//', '\\\\'):
                return 'aNumber'
            if _is_identifier(s) and s[:1].islower() and s not in ('new', 'copy', 'yourself', 'value') \
                    and not (s[:2] in ('is', 'as') and s[2:3].isupper()):
                return s
        return 'anObject'

    # -- flow ----------------------------------------------------------------------
    def check_unreachable(self, stmts: list[Node], close: int) -> None:
        """Statements after one that always returns (`^ x`, or an if/else whose
        branches both return). `close` is the offset of the enclosing ']'."""
        if self.broken:
            return
        for i, st in enumerate(stmts[:-1]):
            why = _always_returns(st)
            if why:
                text = self.sf.text
                end = _statement_end(text, st)
                nxt = stmts[i + 1]
                self.diag(nxt.start, max(_statement_end(text, stmts[-1]), nxt.start + 1), WARNING,
                          f'Unreachable code: {why}', 'unreachable',
                          {'delete': [end, close], 'text': '\n' if text[close - 1:close] == '\n' else ''},
                          unnecessary=True)
                return

    def check_nil_reads(self, m: MethodDef, scope: Scope) -> None:
        """Method temporaries read before their first assignment. Only straight-line
        top-level statements are followed; anything touched inside a block is dropped."""
        if self.broken or m.body is None:
            return
        pending = set()
        for t in m.body.temps:
            b = scope.bindings.get(t.name)
            if b is not None and b.start == t.start and b.writes > 0 and b.reads > 0:
                pending.add(t.name)
        if not pending:
            return

        def visit(node: Node) -> None:
            if not pending:
                return
            if isinstance(node, Var):
                if node.name in pending:
                    pending.discard(node.name)
                    self.diag(node.start, node.end, WARNING,
                              f"'{node.name}' is nil here: it is not assigned before this use",
                              'nil-temp', {'name': node.name})
            elif isinstance(node, Assign):
                visit(node.value)
                pending.discard(node.target.name)
            elif isinstance(node, Send):
                r = node.receiver
                if isinstance(r, Var) and r.name in pending and node.selector in NIL_TESTS:
                    pending.discard(r.name)  # `x ifNil: [x := ...]`: testing is fine
                elif not isinstance(r, CascadeRef):
                    visit(r)
                for a in node.args:
                    visit(a)
            elif isinstance(node, Block):
                pending.difference_update(_var_names(node))
            else:
                for c in _children(node):
                    visit(c)

        for st in m.body.statements:
            visit(st)

    # -- unused instance variables -------------------------------------------------
    def method_names(self, m: MethodDef, path: str) -> set[str]:
        """Variable names (and identifier-like symbols/strings) a method mentions."""
        return _memo(self.ws, 'names', m, lambda m: self._method_names(m, path))

    def _method_names(self, m: MethodDef, path: str) -> set[str]:
        sf = self.ws.files.get(path)
        if sf is None or m.body is None:
            return set()
        broken = any(d.severity == ERROR and m.body_open <= d.start < m.body_end for d in sf.tonel.diags)
        out: set[str] = set()
        if broken:  # partial AST: fall back to every identifier token
            lx = Lexer(sf.text, m.body_open + 1, [])
            while True:
                t = lx.next()
                if t.kind == 'eof' or t.start >= m.body_end:
                    break
                if t.kind == 'ident':
                    out.add(t.value)
                elif t.kind in ('symbol', 'string'):
                    out.add(t.value.strip("#'"))
            return out
        stack: list[Node] = list(m.body.statements)
        while stack:
            n = stack.pop()
            if isinstance(n, Var):
                out.add(n.name)
            elif isinstance(n, Lit) and n.kind in ('symbol', 'string') and isinstance(n.value, str):
                out.add(n.value.strip("'"))
            stack.extend(_children(n))
        return out

    def check_unused_fields(self, d: ClassDef) -> None:
        ws = self.ws
        if not (d.inst_vars or d.class_inst_vars or d.class_vars):
            return
        if ws.ws_classes.get(d.name, (None, None))[1] != self.sf.path:
            return
        ws_subs, img_subs = ws.all_subclasses(d.name)
        if img_subs or any(ws.ws_classes[c][0].kind == 'Trait' for c in ws_subs):
            return  # code we can't see may use them
        flags = [_text_flags(ws, sf) for sf in ws.files.values()]
        if any(f[1] for f in flags):
            return
        used = {'instance': set(), 'class': set()}
        for c in [d.name] + ws_subs:
            for side in used:
                for impls in ws.methods.get((c, side), {}).values():
                    for m, path in impls:
                        used[side] |= self.method_names(m, path)
        for f in flags:
            if f[2]:  # identifiers quoted in files that use instVarNamed:
                used['instance'] |= f[2]
                used['class'] |= f[2]
        # a SharedPool's class variables are used by the classes that import the pool
        pool = any(ci.name == 'SharedPool' for ci in ws.chain(d.name)[0])
        for decls, key, side, what in (
                (d.inst_vars, 'instVars', ('instance',), 'Instance variable'),
                (d.class_inst_vars, 'classInstVars', ('class',), 'Class-instance variable'),
                ([] if pool else d.class_vars, 'classVars', ('instance', 'class'), 'Class variable')):
            for v in decls:
                if any(v.name in used[s] for s in side):
                    continue
                where = d.name + (' or its subclasses' if ws_subs else '')
                self.diag(v.start, v.end, HINT, f"{what} '{v.name}' is never used in {where}",
                          'unused-field', {'name': v.name, 'delete': _list_item_span(d, key, v),
                                          'text': '[ ]' if len(decls) == 1 else ''},
                          unnecessary=True)

    def pools(self) -> list[str]:
        out: list[str] = []
        for ci in self.ws.chain(self.cls)[0]:
            e = ci.definition.entries.get('pools') if ci.definition is not None else None
            if e is not None and e.value.kind == 'list':
                out += [it.value for it in e.value.value if isinstance(it.value, str)]
        return out

def _chain(scope: Scope | None):
    while scope is not None:
        yield scope
        scope = scope.parent


def _keywords(selector: str) -> list[str]:
    return [k + ':' for k in selector.split(':')[:-1]]


def _is_identifier(s: str) -> bool:
    return bool(s) and (s[0].isalpha() or s[0] == '_') and all(c.isalnum() or c == '_' for c in s)


NEW_SELECTORS = ('new', 'new:', 'basicNew', 'basicNew:')
# reflection that changes the class of an existing object
CLASS_CHANGERS = ('adoptInstance:', 'primitiveChangeClassTo:', 'changeClassTo:', 'become:',
                  'becomeForward:', 'becomeForward:copyHash:', 'elementsExchangeIdentityWith:')
NIL_TESTS = {'isNil', 'notNil', 'ifNil:', 'ifNotNil:', 'ifNil:ifNotNil:', 'ifNotNil:ifNil:',
             'isEmptyOrNil', '==', '~~', '=', '~='}


def _cache(ws: 'Workspace') -> dict:
    """Checker data shared by all analyses of a workspace. Entries are keyed by object
    identity (MethodDef, file text), so they never go stale; dead ones are dropped
    wholesale when the cache grows large."""
    c = ws.__dict__.get('_checker_cache')
    if c is None or sum(len(v) for v in c.values()) > 200_000:
        c = ws.__dict__['_checker_cache'] = {}
    return c


def _memo(ws: 'Workspace', kind: str, m: MethodDef, fn):
    d = _cache(ws).setdefault(kind, {})
    hit = d.get(id(m))
    if hit is not None and hit[0] is m:
        return hit[1]
    r = fn(m)
    d[id(m)] = (m, r)
    return r


def _text_flags(ws: 'Workspace', sf) -> tuple[bool, bool, set[str]]:
    """(sets ivars reflectively or changes classes, uses instVarAt:, names quoted in a
    file that uses instVarNamed:) for one file, cached per text."""
    d = _cache(ws).setdefault('text', {})
    hit = d.get(sf.path)
    if hit is not None and hit[0] is sf.text:
        return hit[1]
    t = sf.text
    r = (any(w in t for w in ('instVarNamed:', 'instVarAt:', *CLASS_CHANGERS)),
         'instVarAt:' in t,
         set(re.findall(r"[#']([A-Za-z_]\w*)", t)) if 'instVarNamed:' in t else set())
    d[sf.path] = (t, r)
    return r


def _children(node: Node):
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


def _var_names(node: Node) -> set[str]:
    out = set()
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, Var):
            out.add(n.name)
        stack.extend(_children(n))
    return out


def _collect_assigns(m: MethodDef) -> tuple[dict[int, list[Assign]], dict[str, list[Assign]]]:
    """Assignments in a method: to its temps (keyed by declaration offset) and to
    anything else (instance variables..., keyed by name)."""
    local: dict[int, list[Assign]] = {}
    other: dict[str, list[Assign]] = {}
    if m.body is None:
        return local, other
    top = {d.name: d.start for d in list(m.args) + m.body.temps + m.body.pragma_temps}
    stack: list[tuple[Node, list[dict]]] = [(st, [top]) for st in m.body.statements]
    while stack:
        node, scopes = stack.pop()
        if isinstance(node, Assign):
            name = node.target.name
            key = next((s[name] for s in reversed(scopes) if name in s), None)
            if key is None:
                other.setdefault(name, []).append(node)
            else:
                local.setdefault(key, []).append(node)
            stack.append((node.value, scopes))
        elif isinstance(node, Block):
            inner = scopes + [{d.name: d.start for d in node.params + node.temps}]
            stack.extend((st, inner) for st in node.body)
        else:
            stack.extend((c, scopes) for c in _children(node))
    return local, other


def _always_returns(node: Node) -> str | None:
    """Why `node` never completes normally (returns from the method), or None."""
    if isinstance(node, Return):
        return 'the statement before returns (^)'
    if isinstance(node, Send) and node.selector in ('ifTrue:ifFalse:', 'ifFalse:ifTrue:',
                                                   'ifNil:ifNotNil:', 'ifNotNil:ifNil:') \
            and all(isinstance(a, Block) and any(_always_returns(s) for s in a.body) for a in node.args):
        return f'both branches of the #{node.selector} before it return'
    return None


def _statement_end(text: str, node: Node) -> int:
    """End offset of a statement including closing parentheses the AST doesn't record."""
    lx = Lexer(text, node.start, [])
    depth = 0
    while True:
        t = lx.next()
        if t.kind == 'eof' or t.start >= node.end:
            break
        depth += (t.kind == '(') - (t.kind == ')')
    end = node.end
    lx.reset(node.end)
    while depth > 0:
        t = lx.next()
        if t.kind != ')':
            break
        end = t.end
        depth -= 1
    return end


def _list_item_span(d: ClassDef, key: str, v: Decl) -> list[int] | None:
    """Range to delete to remove `v` from the class definition's #key list."""
    e = d.entries.get(key)
    if e is None or e.value.kind != 'list':
        return None
    items = e.value.value
    idx = next((i for i, it in enumerate(items) if it.start <= v.start < it.end), None)
    if idx is None:
        return None
    if len(items) == 1:
        return [e.value.start, e.value.end]  # replaced by '[ ]'
    if idx > 0:
        return [items[idx - 1].end, items[idx].end]
    return [items[0].start, items[1].start]


def _article(word: str) -> str:
    return 'an' if word[:1] in 'AEIOUaeiou' and word[:1] else 'a'


def _walk(nodes):
    stack = list(nodes)
    while stack:
        n = stack.pop()
        yield n
        stack.extend(_children(n))


def _root(node: Node) -> str | None:
    """Name of the variable a message chain starts at: `super new foo: 1` -> 'super'."""
    while True:
        if isinstance(node, (Send, Cascade)):
            node = node.receiver
        elif isinstance(node, CascadeRef):
            node = node.target
        elif isinstance(node, Assign):
            node = node.value
        else:
            return node.name if isinstance(node, Var) else None
