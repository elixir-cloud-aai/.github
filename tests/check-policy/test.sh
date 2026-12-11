#!/usr/bin/env bash
# Tests of the check-policy action's script (`check.py`): the engine's
# command line, the reading of its results, which results fail the check,
# and that private items never reach annotations or the summary (against a
# stand-in for the engine). Standard library only (unittest), like the
# script.
set -euo pipefail
cd "$(dirname "$0")/../.."
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover --start-directory tests/check-policy \
  --pattern 'test_*.py' --verbose
