#!/bin/zsh
set -eu

ROOT=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
exec /bin/sh "$ROOT/scripts/start_macos.sh"
