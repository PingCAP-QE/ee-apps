#!/usr/bin/env bash
# Prepare the two file trees for a rolling deployment. Inputs must be clean
# Vite builds (not previously combined rollout directories).
set -euo pipefail
previous=${1:?previous dist required}
current=${2:?current dist required}
out=${3:?new output directory required}
mkdir "$out"
for phase in stage switch; do
  dest=$out/$phase
  mkdir -p "$dest/assets"
  for source in "$previous" "$current"; do
    for asset in "$source"/assets/*; do
      name=$(basename "$asset")
      if [[ -f "$dest/assets/$name" ]]; then
        cmp "$asset" "$dest/assets/$name"
      else
        cp "$asset" "$dest/assets/"
      fi
    done
  done
  if [[ $phase == stage ]]; then
    cp "$previous/index.html" "$dest/"
  else
    cp "$current/index.html" "$dest/"
  fi
done
