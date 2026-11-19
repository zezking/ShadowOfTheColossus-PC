#!/usr/bin/env bash
# sotc: direct start of Shadow of the Colossus with the build in out/ (BB_PREBUILT=1: no rebuild).
#   bash sotc.sh [extra bb-probe arguments]
# Rebuild after pulling updates once with: bash build.sh
set -euo pipefail
cd -- "$(dirname -- "$0")"
BRANCH=$(git branch --show-current)
if [[ $BRANCH != linux-native ]]; then
    git checkout linux-native
fi
export BB_PREBUILT=1
export SOTC_MODES="${SOTC_MODES:-fps60}"
exec bash run.sh "$@"
