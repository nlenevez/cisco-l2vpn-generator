#!/usr/bin/env bash
# Build an offline install bundle (tool + wheels) for the running Python.
set -euo pipefail
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
ver=$(sed -n 's/^version *= *"\(.*\)"/\1/p' pyproject.toml)
pyv=$($PY -c 'import sys; print(f"{sys.version_info[0]}{sys.version_info[1]}")')
name="xr-l2vpn-bundle-${ver}-py${pyv}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
out="$work/$name"
mkdir -p "$out/wheels" dist

$PY -m pip wheel --quiet --wheel-dir "$out/wheels" --requirement requirements.lock
$PY -m pip wheel --quiet --no-deps --wheel-dir "$out/wheels" .

$PY -m venv "$work/check"
"$work/check/bin/pip" install --quiet --no-index --find-links "$out/wheels" xr-l2vpn
"$work/check/bin/xr-l2vpn" -f examples/lab.yml validate >/dev/null
"$work/check/bin/python" -c "import ncclient, xr_l2vpn.deploy"

cp -r README.md docs examples requirements.lock "$out/"
$PY - "$work" "$name" <<'EOF'
import hashlib, sys, tarfile
work, name = sys.argv[1], sys.argv[2]
tgz = f"dist/{name}.tar.gz"
with tarfile.open(tgz, "w:gz") as t:
    t.add(f"{work}/{name}", arcname=name)
digest = hashlib.sha256(open(tgz, "rb").read()).hexdigest()
open(f"{tgz}.sha256", "w").write(f"{digest}  {name}.tar.gz\n")
EOF
echo "dist/$name.tar.gz ($(ls "$out/wheels" | wc -l) wheels)"
