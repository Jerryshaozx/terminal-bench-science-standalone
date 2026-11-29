#!/bin/bash
# Terminal-Bench verifier entry point.
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${PYTHON:-python3}" "$HERE/verifier.py"
