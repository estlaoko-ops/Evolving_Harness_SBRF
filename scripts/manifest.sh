#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
export LC_ALL=C
find agents config core evolution integrations runtime scheduler scripts skills tests start.sh -type f ! -name '.DS_Store' ! -name '*.pyc' | sort | while read -r file; do
  shasum -a 256 "$file"
done > SHA256SUMS
