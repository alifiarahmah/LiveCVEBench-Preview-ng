#!/bin/sh
set -eu

repo_root=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
exec docker build --tag livecvebench/test-tools:1 "$repo_root/tools/test-tools"
