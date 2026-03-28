#!/bin/bash
# Launch autotalk — hands-free voice for Claude Code
#
# Usage:
#   ./run.sh                    # default: clipboard mode, base.en model
#   ./run.sh --model small.en   # better accuracy, slower
#   ./run.sh --mode print       # test mode, don't inject
#   ./run.sh --target Terminal   # inject into Terminal.app specifically

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/autotalk.py" "$@"
