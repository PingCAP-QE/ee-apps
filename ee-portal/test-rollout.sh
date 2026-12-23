#!/usr/bin/env bash
# Exercise the exact assembly path used by the release workflow.
set -euo pipefail
cd "$(dirname "$0")"
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
for v in old new; do
  mkdir -p "$root/$v/assets"
  echo "$v" >"$root/$v/assets/$v.js"
  echo common >"$root/$v/assets/common.css"
  echo "<script src=\"/web/assets/$v.js\"></script><link href=\"/web/assets/common.css\">" >"$root/$v/index.html"
done
assemble() { bash prepare-rollout.sh "$root/old" "$root/new" "$root/$1"; }
assemble ok
cmp "$root/old/index.html" "$root/ok/stage/index.html"
cmp "$root/new/index.html" "$root/ok/switch/index.html"
diff -r "$root/ok/stage/assets" "$root/ok/switch/assets"
for v in old new; do
  cmp "$root/$v/assets/$v.js" "$root/ok/stage/assets/$v.js"
  mv "$root/$v/assets/$v.js" "$root/missing"
  if assemble "missing-$v"; then
    echo "accepted a missing $v entry script" >&2
    exit 1
  fi
  mv "$root/missing" "$root/$v/assets/$v.js"
done
echo different >"$root/new/assets/common.css"
if assemble collision; then
  echo "accepted a conflicting asset" >&2
  exit 1
fi
echo "PASS compatible shells, missing assets and collisions"
