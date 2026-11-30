#!/usr/bin/env bash
# Maintainers only (needs internet): refresh wheels/ for Python 3.12 x86_64, e.g. in
# registry.access.redhat.com/ubi10/python-312-minimal.
set -euo pipefail
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
rm -rf wheels
mkdir wheels
$PY -m pip download --quiet --disable-pip-version-check --only-binary=:all: \
  --dest wheels --requirement requirements.lock "setuptools==84.2.1"
ls wheels
