# smalltalk-ls

A small language server for **Tonel** `.st` files, the format Git-S (Squeak) and
Iceberg (Pharo) write to disk. Pure Python 3 standard library, no dependencies.

## Files

| Path | What |
|---|---|
| `~/.local/share/smalltalk-ls/` | server (`server.py`, `tonel.py`, `analysis.py`), `dump-image.sh`, `image.txt` |
| `~/.config/nvim/lua/plugins/smalltalk-ls.lua` | LazyVim spec that starts the server for `*.st` files |

**Uninstall:** `~/.local/share/smalltalk-ls/uninstall.sh` (removes both), then restart Neovim.

## What it does

The project root is the nearest directory with `.git-s-metadata` or `.git`. Every
`.st` file under it is indexed and checked, so workspace diagnostics
(`<leader>xx` or `<leader>sd` in LazyVim) list problems in all files, not only open ones.

**Diagnostics**
- Tonel/STON syntax: missing or trailing commas, unclosed `{ [ (`, bad method headers, unclosed method bodies
- Smalltalk syntax errors inside methods
- undeclared variables (the superclass chain, including image classes, is used to know inherited instance variables)
- lowercase class variables (Squeak refuses to load those without a prompt)
- instance variables that are already defined in a superclass, unknown superclasses
- messages nobody understands: `self foo`, `SomeClass foo`, `'abc' foo`, and selectors that exist nowhere at all.
  Receivers are typed from `self`/`super`, class names, literals, `X new`, and temps/instance variables whose
  every assignment is such an expression (`x := OrderedCollection new` → "an OrderedCollection (from ...)").
  The message also points out class-side/instance-side mix-ups (`self new foo`, `self class foo`) and an
  image class used where a project class implements the message (`ResourceManager` vs `GameResourceManager`)
- keyword messages missing parentheses: `self form: AssetLoader loadX: 'a'` is one `#form:loadX:` message
- a variable used as a message: `x min self foo` (missing `:`), `self foo` + newline + `temp bar` (missing `.`)
- temporaries that are never assigned (always nil), or read before their first assignment
- unreachable code after `^` (or after an `ifTrue:ifFalse:` whose branches both return)
- unused instance/class variables (hint; skipped when subclasses outside the workspace exist)
- unused temporaries, temporaries that are only assigned, `^True` (the class) instead of `^true`
- assigning to arguments or to `self`/`super`/`nil`/...

**Navigation / editing** (LazyVim default keys)
- `K` hover: class chain/ivars/comment, variable kind, selector implementors
- `gd` definition: class, instance variable, temp/arg, method implementors (receiver-aware for `self`/`super`/`ClassName`)
- `gr` references: senders of a selector, uses of a class/variable
- `<leader>ss` / `<leader>sS` document / workspace symbols. Workspace search is fuzzy and camel-case aware
  (`gRM`, `getres` find `getParentResourceManager`); `Factory>>init` or `fac init` limits methods to matching classes
- `gI` implementations: every implementor of the selector under the cursor; on a class, its subclasses
- `gai` / `gao` incoming / outgoing calls (call hierarchy): senders grouped by method (receiver-aware:
  `self foo` in a class that overrides `foo` doesn't count as a caller of the superclass method), and the
  sends inside a method with their workspace implementors (image-only selectors are listed as `#selector`)
- type hierarchy, no default key: `:lua vim.lsp.buf.typehierarchy("supertypes")` / `("subtypes")` on a class
  name, `self`/`super`, or anywhere in a method/class. Image classes have no file, so they are shown at the
  workspace line that referenced them (e.g. the `#superclass : #Morph` entry); image-only subclasses are not listed
- signature help for keyword messages: pops up (noice) after typing `:` or a space inside `foo: x bar: `,
  showing matching selectors with argument names; insert-mode `<C-k>` / normal `gK` show it on demand
- semantic highlighting on top of the `st` syntax: classes (image classes as builtin), instance/class
  variables, arguments, temps, sends of workspace vs. image methods, `self`/`super`, `true`/`false`/`nil`,
  symbols, Tonel keys and pragmas. Undeclared variables use `@lsp.type.unresolvedReference` (undercurled by tokyonight)
- folding (LazyVim uses LSP folds automatically): `zc`/`zo`/`za`, `zM`/`zR`; folds for the class definition,
  each method, its metadata block, multi-line comments and blocks
- code lens `N senders · M implementors` over each method: off by default in LazyVim, `<leader>cC` shows them
- selection ranges (expand: token, expression, parentheses, statement, body, method) for Neovim 0.12's `an`/`in`; Neovim 0.11 doesn't use them
- completion: variables in scope, instance variables, classes, selectors (receiver-aware after `self`, `super`, `ClassName`)
- `<leader>ca` quick fixes: add missing parentheses, remove trailing comma, declare as temp/instance variable, remove unused temp, capitalize class variable, "did you mean" corrections, insert missing `:`/`.`, `self new foo`/`self class foo`, create a method stub for a message the (project) receiver doesn't understand, remove unreachable code or an unused instance variable
- `<leader>cr` rename temps, arguments, instance and class variables

## Formatting

`formatter.py`, used for `<leader>cf` and **format on save** (LazyVim's default; turn it
off with `<leader>uf`, or for this buffer only with `<leader>uF`). It only changes whitespace between tokens:

- Tonel layout as Git-S writes it: `Class {` with one `#key : value` per line (key order
  and quoting kept), metadata `{ ... }` directly above `Foo >> bar: a [`, one blank line
  between chunks, one newline at the end, the class comment kept verbatim
- method bodies keep your line breaks but are re-indented with tabs: one level per
  bracket opened on an earlier line, one extra for continuation lines (`ifTrue:`,
  cascades, keyword arguments); a line starting with `]`/`)`/`}` lines up with the
  line that opened it. At most one blank line right after the method's `[` (Squeak's
  template has one), none before its `]`,
  runs of blank lines collapse to one, no trailing whitespace
- spacing: `a := b + c`, `foo: bar`, `^ x`, `x.`/`x;` then one space, `(x)`, `| a b |`,
  `[ :x | x ]`. Other blocks get `[ x ]` only if you already put a space inside, else stay `[x]`.
  Negative literals (`3 - -1`) are never split; spacing inside `#( )`, `#[ ]`, pragmas
  and around comments is kept (runs of spaces collapse); lines inside multi-line
  strings/comments are never touched

Safety: every formatted chunk is re-lexed and compared token by token (comments and
strings included) with the original; on any difference, or if the chunk has a syntax
error, it is left exactly as it was. Range formatting formats the methods touching the range.

## Image knowledge (`image.txt`)

Knowing which classes, instance variables and selectors exist in the Squeak image
(Morph, SketchMorph, GitAssetLoader, ...) is what makes most checks precise. It comes
from `image.txt`, generated by

    ~/.local/share/smalltalk-ls/dump-image.sh [path/to/Squeak.image]

It copies the image to a temp dir and runs it headless, so your real image (even
a running one) is never touched. Re-run it after installing packages into the
image, then `:LspRestart`. Classes of your own packages (`package.st` names) are
taken from the files, never from the possibly outdated image.

Without `image.txt` the server still works, but checks that need the image are
skipped or reported at a lower severity.

## Command line

    python3 ~/.local/share/smalltalk-ls/server.py --check [dir]

prints every diagnostic as `file:line:col: severity: message` and exits non-zero
if there are errors.

    python3 ~/.local/share/smalltalk-ls/server.py --format [--diff|--write] PATH...

formats `.st` files (PATHs may be directories): by default prints a unified diff and
exits 1 if anything would change, `--write` rewrites the files.

## How it stays fast

- Incremental text sync; edits are only parsed when a request needs them or typing
  pauses. Diagnostics are published after `SMALLTALK_LS_DEBOUNCE` seconds of quiet
  (default 0.15): open files first, then the rest of the workspace one file at a time,
  pausing whenever a request comes in.
- Typing inside a method body re-checks only that file and the few files whose checks
  looked at it (see `interface()` in `analysis.py`). Changing a class definition or the
  set of methods re-checks everything, in the background.
- Files changed on disk are picked up by polling every `SMALLTALK_LS_POLL` seconds
  (default 3; slower for huge trees), or by the editor's file watcher if it offers
  one (Neovim does on macOS/Windows). Open buffers always win over the disk.

## Tests

    python3 -m unittest discover -s ~/.local/share/smalltalk-ls/tests

`tests/lsp_client.py` is a small stdio LSP client for driving the server in tests
(API in its docstring).

## Limits

Type inference covers only `self`, `super`, class names, literals, `X new` and variables
only ever assigned those (no return types of other methods). Squeak
may still behave differently at runtime, and it can't see unsaved changes in the
image. Base syntax highlighting comes from Neovim's built-in `st` (Smalltalk)
syntax; semantic tokens from the server overlay it.
