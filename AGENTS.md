# AGENTS.md

Instructions for working in this repository. Scope: the whole tree.

## What this repository is

LiveCVEBench tasks packaged as Terminal-Bench datasets, plus a driver that
compares an AI agent on a task's original image against a NatGen-transformed
image of the same task. Grades come from each task's bundled tests, run by its
own run-tests.sh (tests/test_func.py and tests/test_vuln.py), so they cover
normal application behavior and whether the vulnerability is fixed.

## Layout

```
scripts/
  natgen_bench.py            # the only entry point; subcommands below
  compare_first_ten_tools.py # separate experiment: original vs baked test env
  src/natgenbench/           # the package (src layout; no __init__.py in src/)
    cli.py                   # dispatcher + bench command
    config.py  layout.py  tasks.py  runner.py  timing.py
    docker/                  # compose, images, profiles, sources, overlay, process, fixture
    report/                  # results.py (summary.md, results.csv), suite.py (tasks.csv)
    transform/               # languages, parser, edits, engine
    utils/                   # process, docker, fs  (no benchmark knowledge)
tasks/
  LiveCVEBench-verified/     # the verified CVE suite
  LiveCVEBench/  PatchEval/  # other bundled datasets
tools/
  NatGen/                    # vendored upstream NatGen
  natgen-parser/languages.so # tree-sitter parsers
runs/natgen-bench/<run>/     # benchmark output
docs/                        # natgen-bench.md, natgen-docker.md, natgen-go-fix.md
```

## Running the benchmark

`scripts/natgen_bench.py` is the single entry point. Without a subcommand the
bench options apply, so every command in `README_EXPERIMENT.md` keeps working.

```bash
.venv/bin/python scripts/natgen_bench.py help          # list commands
.venv/bin/python scripts/natgen_bench.py --help        # bench options
```

### bench (default)

```bash
# first ten verified CVEs, one model, no model calls
.venv/bin/python scripts/natgen_bench.py \
  --first-ten-verified --model deepseek-v4.1-flash --dry-run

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

Selection rules: `--task` matches an exact directory name and errors on an
unknown ID; `--task-id` and `--exclude-task-id` are `fnmatch` globs. Passing
either `--task` or `--task-id` narrows the set; exclusions always apply. Tasks
with missing or irregular bundled grading inputs (no `tests/`, no
`run-tests.sh`, symlinks) report `needs-review` and are skipped before any
image is built. CVE tasks also require reviewed `affected_files` in their
NatGen profile. `--first-ten-verified` requires the verified suite and takes
the first ten `cve-<year>-<id>` directories in lexicographic order.

Omit `--dry-run` to run the benchmark. Use `--model` to select a model:

```bash
.venv/bin/python scripts/natgen_bench.py \
  --first-ten-verified --model deepseek-v4.1-flash
```

Runs default to a timestamped directory under `runs/natgen-bench/`. Pass the
printed path to `--run-dir` to resume from per-task checkpoints. The default
timeouts are 900 seconds for the agent and 300 seconds for tests. Use a fresh
directory when changing timeout budgets.

Other bench flags: `--skip-baseline` (NatGen only), `--reuse-baseline RUN`
(load baseline grades from a previous run), `--checks`, `--profiles`,
`--output`, `--exclude-task-id`.

### time

Reads existing results; needs no Docker, Terminal-Bench, or API key.

```bash
# regenerate time.csv for a run (after moving or renaming it)
.venv/bin/python scripts/natgen_bench.py time runs/natgen-bench/RUN_ID

# suite timings from raw Terminal-Bench run directories
.venv/bin/python scripts/natgen_bench.py time \
  --baseline "$BASELINE_RUN_DIR" --baked "$BAKED_RUN_DIR" \
  --output-dir /tmp/verified-suite-timings
```

Omit `--baked` for a single run; add `--watch` to wait for completion. The
suite mode writes `tasks.csv` and `summary.json` and exits nonzero on
incomplete or mismatched data.

### docker

Applies NatGen to task images or build contexts.

```bash
.venv/bin/python scripts/natgen_bench.py docker --discover-only
.venv/bin/python scripts/natgen_bench.py docker --task cve-2025-10116 --transform-only
.venv/bin/python scripts/natgen_bench.py docker --task my-task \
  --profiles profiles.yaml --repository-source --transform-only
```

### transform

Applies NatGen to a source tree, no Docker.

```bash
.venv/bin/python scripts/natgen_bench.py transform SRC --diff-only
.venv/bin/python scripts/natgen_bench.py transform SRC --output OUT --seed 0
```

`python -m natgenbench` works too, with `PYTHONPATH=scripts/src`.

## Run directory layout

```
runs/natgen-bench/<run>/
  summary.md  results.csv  time.csv  docker.log
  tasks/<cve>/done.json
  tasks/<cve>/baseline/<cve>/          # staged Terminal-Bench dataset
  tasks/<cve>/baseline/<model>/        # panes/ sessions/ commands.txt results.json
  tasks/<cve>/baseline/<model>.log     # console log
  tasks/<cve>/natgen/...               # same shape
  natgen/<cve>/manifest.json  changes.diff  coverage.json
  preparation/<cve>.log
```

## Conventions

- `src/` has no `__init__.py` on purpose. It is a `sys.path` entry, and NatGen
  claims the top-level name `src` for its own absolute imports
  (`from src.data_preprocessors import ...`). The package lives at
  `src/natgenbench/` so both can coexist.
- `utils/` holds generic primitives only (`command`, `CommandFailed`,
  `ConfigurationNeeded`, `managed_container`, `pin_image`, `read_json`,
  `write_json_atomic`, `load_mapping`). Benchmark knowledge belongs in
  `src/natgenbench/`.
- Import submodules directly (`natgenbench.docker.compose`), not through the
  package `__init__`, to avoid import cycles with `natgenbench.tasks`.
- Do not add comments unless asked. Match surrounding style.
- Keep `natgen_bench.py` a thin shim; put logic in the package.

## Verification

```bash
.venv/bin/python -m compileall -q scripts/src scripts/natgen_bench.py
.venv/bin/python scripts/natgen_bench.py help
.venv/bin/python scripts/natgen_bench.py --first-ten-verified --dry-run
.venv/bin/python scripts/natgen_bench.py --dataset tasks/LiveCVEBench-verified --dry-run
.venv/bin/python scripts/natgen_bench.py time runs/natgen-bench/RUN_ID
```

`--first-ten-verified` reports `Selected: 10. Runnable: 10. Needs review: 0.`
The full suite reports `Selected: 183. Runnable: 10. Needs review: 173.` with
the bundled catalog. Add reviewed `affected_files` and `source_roots` in
`--profiles` for other CVEs. `--repository-source` applies to non-CVE tasks.
Editing a task's `task.yaml`, `run-tests.sh`, or `tests/` changes its grading
fingerprint; resume checkpoints recorded before the edit need a fresh
`--run-dir`.

`--fixture` needs `examples/natgen-bench/profiles.yaml` and
`examples/natgen-bench/tasks/`, which are not in this checkout. The verified
suite loads reviewed NatGen profiles from
`examples/natgen-bench/verified-checks.yaml` for the first ten tasks; that
catalog no longer affects grading.
