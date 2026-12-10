#!/usr/bin/env bash
set -euo pipefail
root=$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)
git -C "$root" config --local core.hooksPath .githooks
git -C "$root" config --local --get core.hooksPath
