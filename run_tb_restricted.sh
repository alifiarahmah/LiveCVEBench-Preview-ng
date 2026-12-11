#!/bin/bash

set -euo pipefail

usage() {
    cat <<'EOF'
Usage: ./run_tb_restricted.sh {openhands|terminus-2} --run-id ID [options]

  --model MODEL           Default: openrouter/deepseek/deepseek-v4.1-flash
  --output-path PATH      Default: runs/tb-8cve-natgen
  --task-id GLOB          Include tasks. Repeat to include multiple patterns.
  --exclude-task-id GLOB  Exclude tasks. Repeat to exclude multiple patterns.
  --agent-kwarg KEY=VALUE OpenHands: version, git_version, prompt_template.
                          Terminus-2: max_episodes, parser_name, api_base, temperature.
  --dry-run               Print the command without starting a run.

OpenHands disables its browser tools and uses the dataset's egress proxy.
Its apt-get installer requires the glibc task group.
Terminus-2 stages the tasks on internal-only Docker networks.
EOF
}

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

case "${1:-}" in
    openhands|terminus-2) agent=$1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac

repo_root=$(CDPATH= cd "$(dirname "$0")" && pwd)
cd "$repo_root"
dataset=tasks/LiveCVEBench-verified-8cve
output_path=runs/tb-8cve-natgen
model=openrouter/deepseek/deepseek-v4.1-flash
run_id=
dry_run=false
extra_args=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        --run-id|--model|--output-path|--task-id|--exclude-task-id|--agent-kwarg)
            [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || fail "$1 requires a value."
            case "$1" in
                --run-id) run_id=$2 ;;
                --model) model=$2 ;;
                --output-path) output_path=$2 ;;
                --task-id|--exclude-task-id) extra_args+=("$1" "$2") ;;
                --agent-kwarg)
                    [[ "${2#*=}" != *=* ]] || fail "--agent-kwarg accepts one equals sign."
                    case "$agent:$2" in
                        openhands:version=?*|openhands:git_version=?*|openhands:prompt_template=?*|\
                        terminus-2:max_episodes=?*|terminus-2:parser_name=?*|terminus-2:api_base=?*|terminus-2:temperature=?*)
                            extra_args+=("$1" "$2") ;;
                        *) fail "Unsupported --agent-kwarg for $agent. See --help for supported keys." ;;
                    esac
                    ;;
            esac
            shift 2
            ;;
        --dry-run) dry_run=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) fail "Unknown option: $1" ;;
    esac
done

[[ "$run_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || fail "Supply --run-id with letters, digits, dots, dashes or underscores."
if [[ "$agent" == openhands ]]; then
    extra_args+=(--exclude-task-id 'cve-2025-59531*')
else
    dataset="$output_path/.restricted-datasets/$run_id"
fi

command=(
    "$repo_root/.venv/bin/tb" run
    --dataset-path "$dataset"
    --agent "$agent"
    --model "$model"
    --n-attempts 1 --n-concurrent 1
    --global-agent-timeout-sec 1200 --global-test-timeout-sec 300
    --no-cleanup --no-upload-results
    --output-path "$output_path" --run-id "$run_id"
    ${extra_args[@]+"${extra_args[@]}"}
)

if "$dry_run"; then
    printf '%q ' "${command[@]}"
    printf '\n'
    exit 0
fi

if [[ "$agent" == openhands ]]; then
    docker image inspect egress-allowlist:latest >/dev/null ||
        fail "OpenHands requires the dataset's egress-allowlist:latest image."
    if [[ -z "${LLM_API_KEY:-}" ]]; then
        LLM_API_KEY=$("$repo_root/.venv/bin/python" -B - <<'PY'
import os
from dotenv import load_dotenv

load_dotenv(".env")
print(os.getenv("LLM_API_KEY") or os.getenv("OPENROUTER_API_KEY") or "")
PY
        )
        [[ -n "$LLM_API_KEY" ]] || fail "Set LLM_API_KEY or OPENROUTER_API_KEY for OpenHands."
    fi
    export LLM_API_KEY
    export OPENHANDS_AGENT_ENABLE_BROWSING=false OPENHANDS_ENABLE_BROWSER=false OPENHANDS_RUNTIME=local
    export OPENHANDS_HTTP_PROXY=http://egress:3128 OPENHANDS_HTTPS_PROXY=http://egress:3128
    export OPENHANDS_http_proxy=http://egress:3128 OPENHANDS_https_proxy=http://egress:3128
elif [[ ! -d "$dataset" ]]; then
    [[ ! -e "$output_path/$run_id" ]] || fail "The run has no staged dataset. Use a fresh run ID."
    "$repo_root/.venv/bin/python" -B - "$dataset" <<'PY'
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import yaml

destination = Path(sys.argv[1])
destination.parent.mkdir(parents=True, exist_ok=True)
proxy_variables = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}

with TemporaryDirectory(prefix=".staging-", dir=destination.parent) as scratch:
    staged = Path(scratch) / "dataset"
    shutil.copytree("tasks/LiveCVEBench-verified-8cve", staged)
    for path in sorted(staged.glob("*/docker-compose.yaml")):
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        services = config["services"]
        services.pop("egress", None)
        networks = config["networks"]
        networks.pop("upstream", None)
        networks.setdefault("default", {})
        for name, network in networks.items():
            if network.get("external") or network.get("driver", "bridge") != "bridge":
                raise SystemExit(f"{path}: {name} must be a project-local bridge network")
            network["internal"] = True
        for name, service in services.items():
            if "network_mode" in service or set(service.get("networks", ())) - networks.keys():
                raise SystemExit(f"{path}: {name} must use the project's internal networks")
            if "environment" in service:
                service["environment"] = [
                    entry for entry in service["environment"]
                    if entry.partition("=")[0].lower() not in proxy_variables
                ]
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    staged.rename(destination)
PY
fi

exec "${command[@]}"
