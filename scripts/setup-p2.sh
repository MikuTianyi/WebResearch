#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
case "$#:${1:-}" in
    0:) exec /usr/bin/python3 -I -B scripts/check-p2.py --install ;;
    1:--check) exec /usr/bin/python3 -I -B scripts/check-p2.py ;;
    *) echo 'Usage: bash scripts/setup-p2.sh [--check]' >&2; exit 2 ;;
esac
