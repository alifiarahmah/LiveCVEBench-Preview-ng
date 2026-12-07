#!/bin/bash

set -euo pipefail

usage() {
    cat <<'EOF'
Usage: scripts/flatten-push-image.sh [--dataset 8cve|100cve] [--task ID ...]

Publish locally prepared ghcr.io/alifiarahmah/<cve>:original-unpatched images.
--dataset  Accepts a suite name or its tasks/LiveCVEBench-verified-*cve path.
           Defaults to 8cve.
--task     Select an exact task ID. Repeat to select multiple tasks.
           Variants share one image per CVE. Omit to push all images in the suite.
EOF
}

repo_root=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
cd "$repo_root"

suite=8cve
tasks=()

while [ $# -gt 0 ]; do
    case "$1" in
        --dataset|--task)
            if [ $# -lt 2 ] || [[ "$2" == -* ]]; then
                echo "$1 requires a value" >&2
                exit 2
            fi
            if [ "$1" = --dataset ]; then
                dataset_arg=${2%/}
                dataset_arg=${dataset_arg#"$repo_root/"}
                dataset_arg=${dataset_arg#./}
                case "$dataset_arg" in
                    8cve|tasks/LiveCVEBench-verified-8cve) suite=8cve ;;
                    100cve|tasks/LiveCVEBench-verified-100cve) suite=100cve ;;
                    *) echo "Unknown dataset: $2" >&2; exit 2 ;;
                esac
            else
                tasks+=("$2")
            fi
            shift
            ;;
        --push) ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

dataset="tasks/LiveCVEBench-verified-$suite"
if [ ! -d "$dataset" ]; then
    echo "Dataset directory does not exist: $dataset" >&2
    exit 2
fi

for task in ${tasks[@]+"${tasks[@]}"}; do
    if ! [[ "$task" =~ ^cve-[0-9]{4}-[0-9]+(-incomplete|-nodescription)?$ ]] || [ ! -f "$dataset/$task/task.yaml" ]; then
        echo "Unknown task in $dataset: $task" >&2
        exit 2
    fi
done

registry=ghcr.io/alifiarahmah
stamp=$(date -u +%Y%m%dT%H%M%SZ)
log_dir=logs
mkdir -p "$log_dir"
log="$log_dir/push-and-test-$suite-$stamp.log"

run() {
    echo "Log: $log"
    echo "Dataset: $dataset"

    if [ "${#tasks[@]}" -eq 0 ]; then
        for task_spec in "$dataset"/cve-*/task.yaml; do
            [ -f "$task_spec" ] || continue
            task_dir=${task_spec%/task.yaml}
            tasks+=("${task_dir##*/}")
        done
    fi

    images=()
    for task in ${tasks[@]+"${tasks[@]}"}; do
        cve=${task%-incomplete}
        cve=${cve%-nodescription}
        [[ "$cve" =~ ^cve-[0-9]{4}-[0-9]+$ ]] || continue
        image="$registry/$cve:original-unpatched"
        if [[ " ${images[*]-} " != *" $image "* ]]; then
            images+=("$image")
        fi
    done

    if [ "${#images[@]}" -eq 0 ]; then
        echo "No CVE images selected in $dataset" >&2
        exit 2
    fi
    for image in "${images[@]}"; do
        if ! docker image inspect "$image" >/dev/null; then
            echo "Prepare the local image $image before pushing." >&2
            exit 1
        fi
    done
    echo "== Logging in to ghcr.io (interactive)"
    docker login ghcr.io
    for image in "${images[@]}"; do
        echo "== Pushing $image"
        docker push "$image"
    done
    echo "== Pushed ${#images[@]} images"

    echo "== Done. Log: $log"
}

run 2>&1 | tee -a "$log"
