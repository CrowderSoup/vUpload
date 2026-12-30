#!/usr/bin/env bash
# Everything the build machine checks before a deploy: the units, then the whole Worker on this machine.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p /tmp/opencode
npm test
python3 dev/check_vupload.py
