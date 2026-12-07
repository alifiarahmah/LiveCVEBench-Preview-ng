# Local OpenCode and NatGen experiment

Compare OpenCode on each task’s original and NatGen-transformed Docker images using the same bundled tests. Grades cover normal application behavior and whether the vulnerability is fixed.

## Latest run

The ten-task GPT‑6.1‑Sol run `20261130t033013.755445z` has one completed pair in this snapshot. `cve-2025-10116` passed all 13 functional checks on both images.

Its NatGen image was marked `built-unverified` because it built successfully and had no configured pre-trial smoke check. The functional tests still ran.

## Prerequisites

- `uv` and Python 3.12 or 3.13. The commands below use Python 3.12.
- A running Docker engine with BuildKit and the Docker Compose v2 plugin. Check access with `docker info` and `docker compose version`.
- Git, a C compiler (`cc`), and a C++ compiler (`c++`) to build the NatGen tree-sitter parser.
- An OpenRouter API key with access to the selected model for live runs.
- For each CVE in a NatGen comparison, a reviewed profile with `source_roots` and `affected_files`. Verified tasks use the file list in the [verified profile catalog](verified-profile-catalog.yaml).

Run the commands in this guide from the repository root. Create the virtual environment and install the pinned dependencies, including Terminal-Bench 0.2.18.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
```

## Quick start

Build the native parser for the NatGen comparison.

```bash
.venv/bin/python scripts/setup.py
```

Set `OPENROUTER_API_KEY` in the repository root’s `.env` file or export it in your shell, then select these three tasks for comparison.

```bash
.venv/bin/python scripts/natgen_bench.py \
  --first-ten-verified --model gpt-6.1-sol \
  --task cve-2025-10116 --task cve-2025-11291 --task cve-2025-11512
```

Add `--dry-run` to see which tasks are runnable and the maximum trial count without making model calls.

## Results

The benchmark prints its run directory under `runs/natgen-bench/`. Open `time.csv` for timings, `summary.md` for paired results, and `results.csv` for per-task grades. `time.csv` updates as tasks finish. The summary and grades are written when the run exits.

See the [benchmark guide](../docs/natgen-bench.md) for advanced options.

## Flatten a local Docker image

```bash
.venv/bin/python scripts/natgen_bench.py flatten local-example:source local-example:flat
```

Use an explicit target tag that is free locally. For a locally cached multi-platform image, use
`--platform linux/amd64` or the desired platform. The command verifies the runtime image
configuration, platform, and single filesystem layer before assigning the target tag. It prints
the image ID, layer digest, platform, size, and declared volume paths as JSON. Use `--log PATH` to
retain a Docker command log. The flattened image records its own creation time and has no build history.

The command works from a fresh, never-started container. The resulting image includes the
underlying image files at declared volume paths. Live volume contents, bind mounts, and
container writes are outside the image. Existing files and runtime labels are preserved.

Run the Docker integration tests with a local BusyBox image.

```bash
docker pull busybox:1.37.0
NATGEN_FLATTEN_FIXTURE=busybox:1.37.0 PYTHONPATH=scripts/src \
  .venv/bin/python -m unittest discover -s scripts/tests -p test_flatten.py
```

## Task description variants

`tasks/LiveCVEBench-verified-100cve/` contains one original task per CVE. The generator creates `-nodescription` siblings with a generic repair request and retains session notes and test access details where applicable. Regenerating refreshes siblings after a source change and detects local edits to generated tasks. The resulting dataset has 200 tasks.

`tasks/LiveCVEBench-verified-8cve/` also includes `-incomplete` tasks with shortened, task-specific descriptions. The variant CSV reports `-incomplete` and `-nodescription` results in separate columns.

Export `OPENROUTER_API_KEY` in your shell before running `tb` directly. The build script creates the shared `livecvebench/test-tools:1` image used by the verified tasks.

```bash
.venv/bin/python scripts/natgen_bench.py descriptions build
./scripts/build_test_tools.sh
.venv/bin/tb run --dataset-path tasks/LiveCVEBench-verified-100cve \
  --agent opencode --agent-kwarg version=2.2.5 --model openrouter/deepseek/deepseek-v4.1-flash \
  --n-attempts 1 --n-concurrent 1 --no-rebuild --no-cleanup --no-upload-results \
  --output-path runs/descriptions --run-id deepseek-flash
.venv/bin/python scripts/natgen_bench.py descriptions report runs/descriptions/deepseek-flash
```

Both variants resolve to the original task's image tags. The serial run reuses each locally built image, including database images, and starts a separate Compose project per trial.

`summary.md` shows each model's success rates for the original tasks and one description variant per CVE, the change in percentage points, and the number solved only in each condition. `pairs.csv` records both outcomes for each CVE. To combine models, pass their run directories to `descriptions report` with `--output-dir runs/descriptions/comparison`.

### Export results by variant

Export the saved Terminal-Bench results for the latest run under `runs/baseline-8cve`.

```bash
.venv/bin/python scripts/natgen_bench.py descriptions export runs/baseline-8cve
```

The command writes `variant-results.csv` in the selected run directory. The CSV has one row per CVE, with separate `baseline`, `incomplete`, and `nodescription` columns. The final rows show the number of passed, failed, and selected tasks for each variant. Missing results and grading errors appear in the per-CVE rows.

Pass a timestamped run directory to export a specific run. Use `--output-dir` to write the CSV elsewhere.
