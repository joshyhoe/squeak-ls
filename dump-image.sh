#!/usr/bin/env bash
# Dump the class library of a Squeak image (classes, instance/class variables,
# selectors, globals) into image.txt next to this script. smalltalk-ls uses it to
# know what exists in the image (SketchMorph's ivars, GitAssetLoader, ...).
#
# The image is COPIED to a temp dir and run headless, so your real image (even a
# running one) is never touched. Run it again whenever you install new packages.
#
# Usage: dump-image.sh [path/to/Some.image]
#   default: $SMALLTALK_LS_IMAGE, else the most recently modified *.image under ~
#   VM:      $SMALLTALK_LS_VM, else the all-in-one bundle's VM, else `squeak` on PATH
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
image=${1:-${SMALLTALK_LS_IMAGE:-}}
if [[ -z $image ]]; then
  image=$(find "$HOME" -maxdepth 7 -name '*.image' -not -path '*/.cache/*' \
            -not -path '*/.local/share/Trash/*' -printf '%T@ %p\n' 2>/dev/null \
          | sort -rn | head -1 | cut -d' ' -f2-)
fi
[[ -n $image && -f $image ]] || { echo "No Squeak image found; pass its path." >&2; exit 1; }
image=$(cd "$(dirname "$image")" && pwd)/$(basename "$image")
imgdir=$(dirname "$image")

vm=${SMALLTALK_LS_VM:-}
if [[ -z $vm && $imgdir == */Contents/Resources ]]; then
  cand="${imgdir%/Resources}/Linux-$(uname -m)/squeak"
  [[ -x $cand ]] && vm=$cand
fi
[[ -z $vm ]] && vm=$(command -v squeak || true)
[[ -n $vm ]] || { echo "No Squeak VM found; set SMALLTALK_LS_VM." >&2; exit 1; }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp "$image" "$tmp/dump.image"
[[ -f ${image%.image}.changes ]] && cp "${image%.image}.changes" "$tmp/dump.changes"
for s in "$imgdir"/*.sources; do [[ -e $s ]] && ln -s "$s" "$tmp/"; done

out="$tmp/image.txt"
cat > "$tmp/dump.st" <<ST
| f tab lf words |
tab := String with: Character tab.
lf := String with: Character lf.
words := [:coll | String streamContents: [:s |
	coll asArray sort do: [:each | s nextPutAll: each asString] separatedBy: [s space]]].
[f := FileStream forceNewFileNamed: '$out'.
[Smalltalk allClassesDo: [:c | | comment |
	comment := [(c comment ifNil: ['']) asString lines
		detect: [:l | l notEmpty] ifNone: ['']] on: Error do: [:e | ''].
	comment := (comment copyReplaceAll: tab with: ' ') first: (comment size min: 300).
	f nextPutAll: 'C', tab, c name, tab,
		(c superclass ifNil: [''] ifNotNil: [:sup | sup name]), tab,
		(c category ifNil: [''] ifNotNil: [:cat | cat asString]), tab,
		(c instVarNames joinSeparatedBy: ' '), tab,
		(words value: c classVarNames), tab,
		(c class instVarNames joinSeparatedBy: ' '), tab,
		comment, lf.
	c selectorsDo: [:sel | f nextPutAll: 'I', tab, sel, lf].
	c class selectorsDo: [:sel | f nextPutAll: 'K', tab, sel, lf]].
 [Smalltalk globals associationsDo: [:a |
	(a value isBehavior) ifFalse: [f nextPutAll: 'G', tab, a key, lf]]]
		on: Error do: [:e | ]]
	ensure: [f close]]
	on: Error do: [:e |
		(FileStream forceNewFileNamed: '$out.err') nextPutAll: e description; close].
Smalltalk quitPrimitive.
ST

echo "Dumping $image ..."
(cd "$tmp" && timeout 300 "$vm" -vm-display-null -vm-sound-null dump.image "$tmp/dump.st") || true
if [[ -f $out.err ]]; then echo "Squeak reported: $(cat "$out.err")" >&2; exit 1; fi
[[ -s $out ]] || { echo "Dump failed (no output)." >&2; exit 1; }
mv "$out" "$here/image.txt"
echo "Wrote $here/image.txt ($(grep -c '^C' "$here/image.txt") classes). Restart the LSP (:LspRestart) to pick it up."
