#!/bin/bash
set -euo pipefail
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
unset PYTHONHOME PYTHONPATH BASH_ENV CDPATH
cd -P -- "$(dirname "$0")"
if [[ $(uname -sm) != 'Darwin arm64' || ! -x /usr/bin/sandbox-exec ]]; then
  echo 'Требуется macOS ARM64 с sandbox-exec.' >&2
  exit 1
fi
export HARNESS_HOME="${HARNESS_HOME:-$HOME/Library/Application Support/EvolvingHarness}"
[[ "$HARNESS_HOME" = /* ]] || exit 1
mkdir -p "$HARNESS_HOME"
if ! shasum -a 256 -c --status SHA256SUMS; then
  echo 'Ошибка проверки комплекта. Проверьте shasum -a 256 -c SHA256SUMS.' >&2
  exit 1
fi
version=$(awk '$2 ~ /^runtime\// {print}' SHA256SUMS | shasum -a 256 | cut -c1-16)
bundle="$HARNESS_HOME/runtime/$version"
if [[ ! -d "$bundle" ]]; then
  mkdir -p "$HARNESS_HOME/runtime"
  stage=$(mktemp -d "$HARNESS_HOME/runtime/.unpack.XXXXXXXX")
  trap 'rm -rf -- "$stage"' EXIT
  tar -xzf runtime/python.tar.gz -C "$stage"
  tar -xzf runtime/ripgrep.tar.gz -C "$stage" --strip-components 1 ripgrep-15.1.0-aarch64-apple-darwin/rg
  tar -xzf runtime/opencode.tgz -C "$stage" package/bin/opencode
  mv "$stage/package/bin/opencode" "$stage/opencode"
  [[ -x "$stage/python/bin/python3.13" && -x "$stage/opencode" ]]
  "$stage/python/bin/python3.13" -IB -c 'import os,sys,shutil
try:
    os.rename(sys.argv[1], sys.argv[2])
except OSError:
    if not os.path.isdir(sys.argv[2]):
        raise
    shutil.rmtree(sys.argv[1])' "$stage" "$bundle"
fi
export HARNESS_BIN="$bundle/opencode"
export PATH="$bundle/python/bin:$PATH"
exec "$bundle/python/bin/python3.13" -I -B core/main.py "$@"
