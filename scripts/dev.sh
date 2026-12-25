#!/usr/bin/env bash
# Launch aws-tui with Textual dev tools (devtools console).
# Theme .tcss edits need a restart: themes load via add_source, not CSS_PATH,
# so dev mode watches no stylesheet.
#
# In a second terminal, run `./scripts/run-with-uv.sh textual console` to see logs.

set -euo pipefail

cd "$(dirname "$0")/.."

exec ./scripts/run-with-uv.sh textual run --dev src/aws_tui/app.py
