#!/bin/sh
# Use the active Python environment, including from outside the checkout.
set -eu
cd "$(dirname "$0")/.."
python -m unittest discover -s tests -v
python -m unittest discover -s tests/integration -v
