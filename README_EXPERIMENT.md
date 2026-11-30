# Local OpenCode and NatGen experiment

Run OpenCode 2.2.5 with `deepseek-v4.1-flash` on the original image and the NatGen-baked image for each task. Both variants use the same reviewed functional checks. The grades measure normal application behavior. Patch effectiveness is outside the grading scope.

## 0. Entry point and subcommands

`scripts/natgen_bench.py` is the benchmark entry point. Without a subcommand the bench options apply, so the commands in this guide are unchanged. The other three commands that used to be separate scripts are now subcommands.

```bash
.venv/bin/python scripts/natgen_bench.py help        # list the commands
.venv/bin/python scripts/natgen_bench.py --help      # bench options
```

| Command | Purpose | Replaces |
| --- | --- | --- |
| `bench` (default) | Run OpenCode on baseline and NatGen images | `natgen_bench.py` |
| `time` | Write `time.csv`, or compare suite timings | `natgen_bench_time.py` |
| `docker` | Apply NatGen to task images or build contexts | `natgen_docker.py` |
| `transform` | Apply NatGen to a source tree | `natgen_transform.py` |

`time` needs no Docker, Terminal-Bench, or API key. It reads results that already exist:

```bash
# rebuild time.csv after a run directory was moved or renamed
.venv/bin/python scripts/natgen_bench.py time runs/natgen-bench/RUN_ID

# suite timings from raw Terminal-Bench run directories
.venv/bin/python scripts/natgen_bench.py time \
  --baseline "$BASELINE_RUN_DIR" --baked "$BAKED_RUN_DIR" \
  --output-dir /tmp/verified-suite-timings
```

Omit `--baked` for a single run and add `--watch` to wait for completion. The suite mode writes `tasks.csv` and `summary.json`.

The code lives in `scripts/src/natgenbench/`; `scripts/natgen_bench.py` is a 12-line shim. See [AGENTS.md](AGENTS.md) for the module layout and conventions.

## 1. Check the local setup

Run the commands from the repository root. On a fresh checkout, create `.venv` and use its Python to build `tools/natgen-parser/languages.so` for the local machine. The build needs Git and a native C/C++ compiler. It initializes the NatGen submodule if needed.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python scripts/setup.py
```

Once Docker is running, check Docker Compose and Terminal-Bench.

```bash
docker info --format '{{.ServerVersion}}'
docker compose version --short
.venv/bin/python -c 'from importlib.metadata import version; print(version("terminal-bench"))'
```

Keep `OPENROUTER_API_KEY` in the repository root’s `.env` file. The benchmark loads it automatically before setup. Values in `.env` take precedence over exported variables.

## 2. Preview the task selection

```bash
.venv/bin/python scripts/natgen_bench.py \
  --first-ten-verified \
  --model deepseek-v4.1-flash \
  --dry-run
```

`--first-ten-verified` selects the first ten CVE directories in lexicographic order. With one model, a complete run schedules up to 20 trials. The dry run makes no model calls.

To select a whole folder, replace `--first-ten-verified` with `--dataset tasks/LiveCVEBench-verified`. You can also pass an individual task directory to `--dataset`, repeat `--task` for exact CVE IDs, or use a quoted `--task-id` glob. Tasks awaiting reviewed checks appear as `needs-review` and are skipped before building images. For the checks catalog format and task profiles, see the [benchmark guide](docs/natgen-bench.md#run-the-verified-cve-suite).

```bash
# the whole verified suite
.venv/bin/python scripts/natgen_bench.py \
  --dataset tasks/LiveCVEBench-verified --dry-run

# exact CVE IDs, repeatable
.venv/bin/python scripts/natgen_bench.py \
  --dataset tasks/LiveCVEBench-verified \
  --task cve-2025-10116 --task cve-2025-10162 --dry-run

# a glob, repeatable, with exclusions
.venv/bin/python scripts/natgen_bench.py \
  --dataset tasks/LiveCVEBench-verified \
  --task-id 'cve-2025-10*' --exclude-task-id 'cve-2025-10357' --dry-run

# a single task directory
.venv/bin/python scripts/natgen_bench.py \
  --dataset tasks/LiveCVEBench-verified/cve-2025-10116 --dry-run
```

`--task` matches an exact directory name and errors on an unknown ID. `--task-id` and `--exclude-task-id` are `fnmatch` globs. Passing either `--task` or `--task-id` narrows the set; exclusions always apply. The same flags work on a real run, so a partial rerun only schedules the selected tasks.

## 3. Run the benchmark

Both images use a default timeout of **900 seconds (15 minutes) for OpenCode** and **300 seconds (5 minutes) for tests**. Set `--global-agent-timeout-sec` or `--global-test-timeout-sec` to override either limit.

Before preparing tasks, the benchmark builds `livecvebench/test-tools:1` from `tools/test-tools` if the tag is missing from the active Docker context.

```bash
.venv/bin/python scripts/natgen_bench.py \
  --first-ten-verified \
  --model deepseek-v4.1-flash
```

The benchmark creates and prints a directory such as `runs/natgen-bench/20261130t023456.123456z` using the current UTC time. To resume from matching task checkpoints, repeat the command with `--run-dir` set to the printed path. Start a fresh run when changing timeout budgets so all trials in the comparison use the same limits. The runner removes each task's image tags after its last trial.

## 4. Read the results

Open the printed run directory and look for these artifacts.

| Artifact | What to look for |
| --- | --- |
| `summary.md` | Completed pairs, skipped pairs, and reasons. |
| `results.csv` | One row per task and model. |
| `time.csv` | Per-task baseline, NatGen preparation, and NatGen trial seconds. |
| `tasks/<task-id>/<stage>/<model>/` | Per-trial logs and raw `results.json` files. For an `error`, inspect the raw `failure_mode` and `parser_results`. |
| `natgen/<task-id>/manifest.json` | Transformation status and any reason a derived image could not be built. |

Terminal-Bench can continue to the tests after an agent timeout. The runner records the trial as `error` when the timeout is present in `failure_mode`, even if the functional tests pass. `No smoke check configured` means the derived image was built without a pre-trial smoke check. A completed pair with that status is `unverified`.

In the earlier `2-first-ten-verified` run, six trials hit the 360-second agent limit. The `cve-2025-10162` baseline hit the 60-second test limit while waiting for its plugin. Its readiness loop allows 60 attempts with three-second sleeps. Two NatGen trials also had separate configuration blockers. `cve-2025-10162` needs a rebuild configuration, and `cve-2025-11307` needs a supported source root.

## 5. Rebuild timings

`time.csv` is written during the run. Rebuild it after moving or renaming a run directory, or compare suite timings across raw Terminal-Bench runs:

```bash
# regenerate time.csv for one run (replace RUN_ID with the printed directory name)
.venv/bin/python scripts/natgen_bench.py time runs/natgen-bench/RUN_ID

# suite timings from raw Terminal-Bench run directories
.venv/bin/python scripts/natgen_bench.py time \
  --baseline "$BASELINE_RUN_DIR" --baked "$BAKED_RUN_DIR" \
  --output-dir /tmp/verified-suite-timings
```

The suite mode writes `tasks.csv` and `summary.json` and exits nonzero on incomplete runs, mismatched test outcomes, or incompatible run settings. Omit `--baked` for a single run and add `--watch` to start the reporter before the runs finish.
