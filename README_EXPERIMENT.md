# Local OpenCode and NatGen experiment

Run OpenCode 2.2.5 with `deepseek-v4.1-flash` on the original image and the NatGen-baked image for each task. Both variants use the same reviewed functional checks. The grades measure normal application behavior. Patch effectiveness is outside the grading scope.

## 1. Check the local setup

Run the commands from the repository root. This guide assumes Docker is running, Docker Compose is installed, and `.venv` contains Python 3.12 or later, Terminal-Bench 0.2.18, and the NatGen dependencies. The NatGen parser is at `tools/natgen-parser/languages.so`.

```bash
docker info --format '{{.ServerVersion}}'
docker compose version --short
.venv/bin/python -c 'from importlib.metadata import version; print(version("terminal-bench"))'
```

Keep `OPENROUTER_API_KEY` in the local `.env` file. The launch command below loads that file for the benchmark subprocess.

## 2. Preview the task selection

```bash
.venv/bin/python scripts/natgen_bench.py \
  --first-ten-verified \
  --model deepseek-v4.1-flash \
  --dry-run
```

`--first-ten-verified` selects the first ten CVE directories in lexicographic order. With one model, a complete run schedules up to 20 trials. The dry run makes no model calls.

To select a whole folder, replace `--first-ten-verified` with `--dataset tasks/LiveCVEBench-verified`. You can also pass an individual task directory to `--dataset`, repeat `--task` for exact CVE IDs, or use a quoted `--task-id` glob. Tasks awaiting reviewed checks appear as `needs-review` and are skipped before building images. For the checks catalog format and task profiles, see the [benchmark guide](docs/natgen-bench.md#run-the-verified-cve-suite).

## 3. Run with longer timeouts

Use **900 seconds (15 minutes) for OpenCode** and **300 seconds (5 minutes) for tests** on both images. The wrapper passes the limits to Terminal-Bench and is removed when the command exits.

```zsh
(
  set -e
  set -a
  source ./.env
  set +a

  tb_with_timeouts=$(mktemp "$PWD/.venv/bin/tb-timeouts.XXXXXX")
  trap 'rm -f "$tb_with_timeouts"' EXIT

  cat > "$tb_with_timeouts" <<'SH'
#!/bin/sh
exec "$(dirname "$0")/tb" "$@" \
  --global-agent-timeout-sec 900 \
  --global-test-timeout-sec 300
SH
  chmod +x "$tb_with_timeouts"

  .venv/bin/python scripts/natgen_bench.py \
    --first-ten-verified \
    --model deepseek-v4.1-flash \
    --tb "$tb_with_timeouts" \
    --run-dir ./runs/natgen-bench/first-ten-900s-300s
)
```

Use a fresh `--run-dir` when changing timeout budgets so all trials in the comparison use the same limits. Repeat the same command with the same directory to resume using matching task checkpoints. The runner removes each task's image tags after its last trial.

## 4. Read the results

In `runs/natgen-bench/first-ten-900s-300s/`, start with:

| Artifact | What to look for |
| --- | --- |
| `summary.md` | Completed pairs, skipped pairs, and reasons. |
| `results.csv` | One row per task and model. |
| `terminal-bench/` | Per-trial logs and raw `results.json` files. For an `error`, inspect the raw `failure_mode` and `parser_results`. |
| `natgen/<task-id>/manifest.json` | Transformation status and any reason a derived image could not be built. |

Terminal-Bench can continue to the tests after an agent timeout. The runner records the trial as `error` when the timeout is present in `failure_mode`, even if the functional tests pass. `No smoke check configured` means the derived image was built without a pre-trial smoke check. A completed pair with that status is `unverified`.

In the earlier `2-first-ten-verified` run, six trials hit the 360-second agent limit. The `cve-2025-10162` baseline hit the 60-second test limit while waiting for its plugin. Its readiness loop allows 60 attempts with three-second sleeps. Two NatGen trials also had separate configuration blockers. `cve-2025-10162` needs a rebuild configuration, and `cve-2025-11307` needs a supported source root.
