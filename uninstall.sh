#!/usr/bin/env bash
# Removes smalltalk-ls completely: the LazyVim plugin spec and this directory.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
spec="$HOME/.config/nvim/lua/plugins/smalltalk-ls.lua"

if [[ -f $spec ]] && grep -q 'smalltalk-ls' "$spec"; then
  rm -- "$spec"
  echo "removed $spec"
fi
if [[ $(basename "$here") == smalltalk-ls ]]; then
  rm -rf -- "$here"
  echo "removed $here"
fi
echo "Done. Restart Neovim."
