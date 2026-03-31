#!/bin/bash
set -euo pipefail
set -a; source "$(dirname "$0")/config.env"; set +a
cd "$(dirname "$0")"
python post.py
