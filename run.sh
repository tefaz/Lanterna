#!/usr/bin/env bash
# Start Lanterna. Extra arguments are passed on, e.g. ./run.sh --port 9000
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { echo "Run ./setup.sh first"; exit 1; }
exec .venv/bin/python -m castreader "$@"
