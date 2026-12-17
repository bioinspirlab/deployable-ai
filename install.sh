#!/bin/bash
set -e
cd "$(dirname "$0")"

# build.sh leaves an egg-info in the repo root. When pip runs with the repo on
# sys.path it discovers that egg-info and reports the package as "already
# satisfied" -- a silent no-op that never installs the wheel or its console
# scripts. Remove it so pip only sees the real site-packages install.
rm -rf lrauv_backseat_triton.egg-info

WHEEL=$(find dist -name "lrauv_backseat_triton-*.whl" | sort -V | tail -1)
if [ -z "$WHEEL" ]; then
    echo "No wheel found in dist/. Run ./build.sh first." >&2
    exit 1
fi

# --user:            system Python is externally managed (PEP 668); install to user site.
# --force-reinstall: version stays 0.1.0, so refresh the code even when already present.
python3 -m pip install --user --force-reinstall "$WHEEL"
