#!/usr/bin/env bash
# Prepare the two file trees for a rolling deployment. Inputs must be clean
# Vite builds. The deployed previous tree can contain older hashed assets.
set -euo pipefail
previous=${1:?previous dist required}
current=${2:?current dist required}
out=${3:?new output directory required}
# Both documents must work before either image is published. A file from
# the other generation must not mask an incomplete input.
python3 - "$previous" "$current" <<'PYTHON'
import re
import sys
from html.parser import HTMLParser
from pathlib import Path


class Shell(HTMLParser):
    def __init__(self, root):
        super().__init__()
        self.root = root
        self.has_entry = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and "src" in attrs:
            url = attrs["src"]
            self.has_entry = True
        elif tag == "link" and attrs.get("rel") in ("stylesheet", "modulepreload"):
            url = attrs.get("href")
        else:
            return
        if not re.fullmatch(r"/web/assets/[A-Za-z0-9_.-]+", url or ""):
            raise SystemExit("invalid Portal asset URL")
        path = self.root / "assets" / url.split("/")[-1]
        if not path.is_file() or not path.stat().st_size:
            raise SystemExit(f"missing or empty entry asset in {self.root}")


for directory in map(Path, sys.argv[1:]):
    shell = Shell(directory)
    shell.feed((directory / "index.html").read_text())
    shell.close()
    if not shell.has_entry:
        raise SystemExit(f"missing entry script in {directory}")
PYTHON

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
