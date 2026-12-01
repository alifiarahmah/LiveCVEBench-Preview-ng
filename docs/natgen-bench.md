# Compare OpenCode on baseline and NatGen images

Use the inventory fixture to check the workflow on Moon before evaluating a
reviewed repair dataset. The fixture contains a small capacity check bug and
three functional tests.

From your local checkout, transfer the driver and fixture to the existing
NatGen installation on Moon.

```bash
ssh Moon 'mkdir -p ~/LiveCVEBench-Preview/{scripts,examples,docs}'
scp -r scripts/src scripts/natgen_bench.py \
  Moon:LiveCVEBench-Preview/scripts/
scp -r examples/natgen-bench Moon:LiveCVEBench-Preview/examples/
scp docs/natgen-bench.md Moon:LiveCVEBench-Preview/docs/
```

On Moon, use the existing NatGen venv and Linux tree-sitter library. The driver
looks for `tb` beside the Python that launches it, then in `.venv-tb`. If your
NatGen venv uses Python 3.11, install Terminal-Bench in a separate Python 3.12
venv as shown below. You can also pass `--tb /path/to/venv/bin/tb`. Docker Compose
must be available to the same user.

```bash
cd ~/LiveCVEBench-Preview
uv venv --python 3.12 .venv-tb
uv pip install --python .venv-tb/bin/python 'terminal-bench==0.2.18'
.venv/bin/python scripts/natgen_bench.py --fixture --dry-run
```

Put `OPENROUTER_API_KEY` in the repository root’s `.env` on Moon or export it in
the shell. The benchmark loads `.env` before setup and gives it precedence over
exported values. Install `python-dotenv` in the venv that launches the driver
to use `.env`. The live fixture makes up
to four paid trials: two models on the baseline and two on the NatGen image.
Each uses OpenCode 2.2.5 inside its own task container.
Terminal-Bench launches its built-in OpenCode agent with the full OpenRouter
model ID and leaves image cleanup to the benchmark driver.
The inventory fixture's smoke check runs with the Python that launches the
driver. It reads the fixture module from each stopped image.

```bash
.venv/bin/python scripts/natgen_bench.py --fixture
```

## Run a reviewed task folder

Copy the reviewed dataset to Moon if it is on your local machine.

```bash
scp -r /path/to/reviewed-tasks Moon:LiveCVEBench-Preview/
ssh Moon
cd ~/LiveCVEBench-Preview
.venv/bin/python scripts/natgen_bench.py --dataset-path reviewed-tasks --repository-source --dry-run
.venv/bin/python scripts/natgen_bench.py --dataset-path reviewed-tasks --repository-source
```

`--dataset` is an alias for `--dataset-path`. Pass a task directory containing
`task.yaml` or a dataset with task directories as direct children. Omit filters
to select every task in the dataset. Repeat `--task` for exact IDs, `--task-id`
for include globs, and `--exclude-task-id` for exclude globs. Quote globs to pass
them to the driver.

```bash
.venv/bin/python scripts/natgen_bench.py --dataset-path reviewed-tasks \
  --task-id 'inventory-*' --task-id 'billing-*' --exclude-task-id '*-draft' \
  --profiles /path/to/profiles.yaml
```

Each task needs a patch-only `task.yaml` with `category: bug-fix`, functional
checks in `tests/`, and `run-tests.sh`. Supply a Dockerfile, a local image in
the profile, or a Compose file with a `client` service. Compose companion
services can use an image or a local build context. Each trial starts its own
containers and project-local volumes. Both stages use the same companion image
tags and startup settings. Compose env files and read-only bind mounts can
reference files inside the task directory.

The runner removes each task's baseline, transformed, and companion image tags
after its trials finish and before the next task starts. Shared image tags and
Docker's build cache are retained. If a tag still cannot be removed after a
retry, the runner logs it to `docker.log` and stops. Resume the stopped run with
`--run-dir` to retry cleanup and reuse completed results for the same task and
grading inputs. Checkpoints created before input fingerprints were recorded
require a fresh run directory.

By default the benchmark tries all four transformations on the exact files in
each task's `affected_files` profile. These are absolute image paths under
`source_roots`. The bundled catalog supplies the paths for the first ten tasks.
For other tasks, set both fields in `--profiles` or use `--repository-source`
to scan the application source tree. Repository mode can discover roots from
the image working directory and common application paths.

Use `rebuild` for compiled or bundled code. An optional `smoke` command should
be a self-contained functional check that can run against each client image.
Both images must pass and produce the same stdout to count as validated.
See [the Docker runner guide](natgen-docker.md).

## Run the verified CVE suite

Select a whole suite or supply one or more task IDs. The dry run lists each
selected task, its review status, and the trial count. Remove `--dry-run` to
start the eligible comparisons.

Pass an OpenRouter `owner/model` ID to `--model`. The CLI adds the
`openrouter/` prefix for OpenCode. You can also pass a prefixed ID or use the
built-in aliases `gpt-6.1-sol` and `deepseek-v4.1-flash`. Repeat `--model` to
select multiple models or omit it to run both defaults.

```bash
.venv/bin/python scripts/natgen_bench.py --dataset tasks/LiveCVEBench-verified \
  --model deepseek/deepseek-v4.1-flash --dry-run

.venv/bin/python scripts/natgen_bench.py --dataset tasks/LiveCVEBench-verified \
  --task cve-2025-10116 --task cve-2025-11291 --model deepseek-v4.1-flash
```

`--first-ten-verified` selects the first ten CVE IDs in lexicographic order.
The built-in catalog is `examples/natgen-bench/verified-checks.yaml`. Tasks
without reviewed checks are reported as `needs-review` before image preparation.
Catalog grades measure normal application behavior. Patch effectiveness is
outside the grading scope.

The bundled catalog covers the first ten tasks. The remaining tasks in the
suite report `needs-review` until they are added:

```bash
.venv/bin/python scripts/natgen_bench.py --first-ten-verified \
  --model deepseek-v4.1-flash --dry-run
# Selected: 10. Runnable: 10. Needs review: 0.
# Maximum trials: 20 (baseline and NatGen)
```

`--docker-prefix PREFIX` names Docker image repositories and Terminal-Bench run
IDs after the run's owner, so images and containers are identifiable on a shared
server. Images become `PREFIX:<task>-<uuid>-<role>`; containers embed it as
`cve-2025-10116-1-of-1-PREFIX_<model-short>`; omit it to keep the default naming.

To add reviewed checks without changing Python, use `--checks PATH` to load
a YAML mapping keyed by task ID. It extends the built-in catalog, and entries
in the supplied file take precedence. Each entry has an `input_digest` and a
`tests` list of reviewed pytest selectors such as `TestApplication::test_home`.
Optional `instruction` and `profile` keys supply a repair prompt override and
NatGen defaults. Fields from `--profiles` take precedence over those defaults.

The digest is the SHA-256 of the UTF-8 text of `task.yaml`, `run-tests.sh`,
`tests/test_func.py`, and `docker-compose.yaml`, in that order. Normalize line
endings to LF and join the file contents with a NUL character. Review the
repair prompt, test setup, Compose configuration, and selected functional
tests before recording the digest. The staged runner preserves the setup
before its `uv run pytest` invocation and runs the selected checks.

If the functional tests use `tests/conftest.py`, review that file and set
`conftest_digest` to the SHA-256 of its UTF-8 text with LF line endings. The
benchmark verifies the digest before staging the file for both variants.

Tasks that use the shared pytest tools record that digest as
`shared_tools_digest` instead, and keep the equivalent `uv run pytest` form as
`input_digest`. The staged runner then keeps the `"${pytest_command[@]}"`
invocation. Recompute both after editing any of the four files:

```bash
.venv/bin/python - <<'PY'
from hashlib import sha256
from pathlib import Path

task = Path("tasks/LiveCVEBench-verified/cve-2025-10116")
files = ("task.yaml", "run-tests.sh", "tests/test_func.py", "docker-compose.yaml")
contents = [(task / name).read_text(encoding="utf-8") for name in files]
print(sha256("\0".join(contents).encode()).hexdigest())
PY
```

## Read the results

The driver prints the directory under `runs/natgen-bench/` at the start and
prints each model's results path after its run. Replace `RUN_ID` below with the
printed directory name.

```bash
# On Moon
less runs/natgen-bench/RUN_ID/summary.md
```

```bash
# From the local machine
scp Moon:LiveCVEBench-Preview/runs/natgen-bench/RUN_ID/summary.md .
scp Moon:LiveCVEBench-Preview/runs/natgen-bench/RUN_ID/results.csv .
```

`summary.md` and the `comparison` column in `results.csv` identify each
task/model pair as `validated`, `unverified`, `skipped`, or `needs-review`.
A derived image
built without a smoke check runs in the unverified group. Each paired rate
uses tasks graded in both stages for that model, including failed tests.
If the affected files yield no edit, the task contributes a baseline grade and
appears as skipped in the paired results. Its `coverage.json` records the
file-level outcomes. Preparation errors and missing grades produce a nonzero
exit status after the driver writes the reports. A selection with zero runnable
tasks also exits nonzero.

The summary links to raw Terminal-Bench results and NatGen manifests. Each
task's trial artifacts live under `tasks/<task-id>/<stage>/<model>/`, next to
the staged dataset in `tasks/<task-id>/<stage>/<task-id>/`. That directory holds
`panes/`, `sessions/`, `commands.txt`, `results.json`, and the console log at
`tasks/<task-id>/<stage>/<model>.log`. NatGen diffs and coverage reports are
under `natgen/<task-id>/`.

The runner refreshes `time.csv` after each task and on exit. Each task/model row
shows baseline TB time, shared NatGen preparation time, and variant TB time in
`h:mm:ss`. Preparation includes the interval from the last baseline TB run
ending to the first variant TB run starting. For skipped variants the runner
uses the recorded preparation end, or the manifest modification time in older
runs. `Skipped` marks a skipped phase. Empty cells indicate unavailable timing.
Each model's total uses unrounded durations. To regenerate the table from a
completed run, even after renaming its folder, run:

```bash
python3 scripts/natgen_bench.py time runs/natgen-bench/RUN_ID
```

### Preparation scope, timings, and reuse

The first-ten checks catalog excludes bundled TCPDF sources from the two voting
applications and bundled `skin/external/` assets from ChurchCRM. These are
task-specific globs relative to each selected source root. Supply an `exclude`
list in `--profiles` to override a task's list. The file-level decisions are in
`coverage.json`. An explicit `--checks` catalog also works on its own when the
bundled catalog is absent.

In addition to total preparation time, `time.csv` reports extraction,
transformation and overlay packaging, derived image build, and smoke validation
in seconds. Missing phase measurements are blank. A cache hit records zero for
the four avoided phases. The total preparation time still includes lookup,
artifact restoration, and staging. Each run's manifest records the underlying
unrounded measurements.

The benchmark retains variants accepted by its configured validator on the local
Docker engine under `natgen-cache:<key>`, with evidence in
`runs/natgen-bench/.variant-cache/`. Reuse requires a matching runnable baseline
image digest, platform, transformation implementation, settings, and validation
inputs. Missing images and damaged evidence cause a rebuild. Each fresh run
performs its own TB trials. Use a fresh `--run-dir` and `--no-variant-cache` for
a cold measurement. Variants with status `built-unverified` still follow the
normal trial policy and are never published to the cache.

Resuming verifies the transformation recipe and baseline image before accepting
the saved grades. For checkpoints created before recipe fingerprints were
recorded, choose a fresh run directory. Their timing reports remain readable
with the `time` subcommand.
