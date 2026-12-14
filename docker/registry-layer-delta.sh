#!/bin/sh
# Usage: registry-layer-delta.sh <repo> <old_tag> <new_tag>
# repo is host/name, e.g. registry.example.com/fubala/fubala; a tag may be a digest.
# Prints each layer of new_tag (digest, size, shared|NEW), the total image size
# and the summed size of blobs in new_tag that are not in old_tag. Plain text.
set -eu
[ "$#" -eq 3 ] || { echo "usage: $0 <repo> <old_tag> <new_tag>" >&2; exit 2; }
REPO="$1"; OLD="$2"; NEW="$3"
HOST="${REPO%%/*}"; NAME="${REPO#*/}"
ACCEPT="Accept: application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
curl -ksSf -H "$ACCEPT" "https://${HOST}/v2/${NAME}/manifests/${OLD}" > "$tmp/old.json"
curl -ksSf -H "$ACCEPT" "https://${HOST}/v2/${NAME}/manifests/${NEW}" > "$tmp/new.json"
python3 -I - "$tmp/old.json" "$tmp/new.json" "$OLD" "$NEW" <<'PY'
import json, sys
old, new = (json.load(open(p)) for p in sys.argv[1:3])
def layers(m): return [(l["digest"], l["size"]) for l in m.get("layers", [])]
o, n = layers(old), layers(new)
have = {d for d, _ in o}
print(f"old: {sys.argv[3]} ({sum(s for _, s in o)} bytes, {len(o)} layers)")
print(f"new: {sys.argv[4]} ({sum(s for _, s in n)} bytes, {len(n)} layers)")
uniq = 0
for i, (d, s) in enumerate(n, 1):
    st = "shared" if d in have else "NEW"
    if st == "NEW" and d not in {x for x, _ in n[:i - 1]}:
        uniq += s
    print(f"{i:3d} {d} {s:>11d} {st}")
print(f"total image size: {sum(s for _, s in n)} bytes ({sum(s for _, s in n)/1e6:.1f} MB)")
print(f"new unique bytes vs old: {uniq} bytes ({uniq/1e6:.1f} MB)")
PY
