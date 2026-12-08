# Compare OpenCode on baseline and NatGen images

Use the inventory fixture to check the workflow on Moon before evaluating a
reviewed repair dataset. The fixture contains a small capacity check bug and
three functional tests.

From your local checkout, transfer the driver and profile catalog to the
existing NatGen installation on Moon.

```bash
ssh Moon 'mkdir -p ~/LiveCVEBench-Preview/{scripts,docs}'
scp -r scripts/src scripts/natgen_bench.py scripts/verified-profile-catalog.yaml \
  Moon:LiveCVEBench-Preview/scripts/
scp docs/natgen-bench.md Moon:LiveCVEBench-Preview/docs/
```

If you have a copy of the inventory fixture, transfer it to
`examples/natgen-bench/` on Moon before using `--fixture`.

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
.venv/bin/python scripts/natgen_bench.py --dataset-path reviewed-tasks --profiles profiles.yaml --dry-run
.venv/bin/python scripts/natgen_bench.py --dataset-path reviewed-tasks --profiles profiles.yaml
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

For CVE tasks, the benchmark tries block swapping, operand swapping, and
`for`/`while` conversion on the exact paths in `affected_files`. These are
absolute image paths under `source_roots`. The verified suite and its supported
subset use the bundled catalog for their file lists. Other datasets can supply
file lists through `--profiles` or `--checks`. Repository-wide transformation
is available for non-CVE tasks outside verified datasets.
See the [verified profile catalog](../scripts/verified-profile-catalog.yaml).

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
Every task is graded by its own bundled tests: the staged `run-tests.sh` runs
the task's `tests/test_func.py` and `tests/test_vuln.py` (`cve-2025-55741`
ships `tests/test_outputs.py` instead). Grades cover normal application
behavior and whether the vulnerability is fixed. A task reports `needs-review`
when its bundled grading inputs are missing or irregular, or when its verified
catalog entry has no `affected_files`.

The dry run reports how many of the first ten tasks have reviewed file lists.

```bash
.venv/bin/python scripts/natgen_bench.py --first-ten-verified \
  --model deepseek-v4.1-flash --dry-run
```

The full-suite selection also skips tasks awaiting file review.

```bash
.venv/bin/python scripts/natgen_bench.py --dataset tasks/LiveCVEBench-verified \
  --model deepseek/deepseek-v4.1-flash --dry-run
```

For affected-file variants, the benchmark runs the staged `run-tests.sh` before
OpenCode. Every collected case in `test_func.py` must pass and every collected
case in `test_vuln.py` must fail an assertion. Both modules must collect cases.
Skipped cases, test errors, and timeouts block the NatGen trial. Tasks with a
combined grader can still receive their baseline grade and need review for NatGen.

Preflight uses a disposable Compose project with private volumes, logs, and
networks. It starts the task services without published ports or internet access,
copies the grader into a running container and removes the project and its
volumes before the agent starts. The NatGen trial uses the checked image ID in
a fresh project. Terminal-Bench copies the bundled tests into that project
after OpenCode finishes. Preflight results are in `manifest.json` and the host
log is `natgen/<task-id>/preflight.log`.

Trials run on internal Compose networks as well: neither the OpenCode phase nor
grading has internet egress, while client-to-service traffic and the host-side
model calls are unaffected. Agents cannot download patches, advisories, or
graded inputs, or install packages from public registries, so task images must
already carry the tools the agent needs. Containers can still reach services
bound to the Docker host itself.

`--docker-prefix PREFIX` names Docker image repositories and Terminal-Bench run
IDs after the run's owner, so images and containers are identifiable on a shared
server. Images become `PREFIX:<task>-<uuid>-<role>`; containers embed it as
`cve-2025-10116-1-of-1-PREFIX_<model-short>`; omit it to keep the default naming.

Add or change verified `affected_files` in the bundled catalog. For other
settings such as `source_roots`, `exclude`, or `rebuild`, pass `--checks PATH`
with a YAML mapping from task IDs to entries containing a `profile` mapping.
Settings in `--profiles` take precedence over `--checks` and catalog defaults.
Both override files ignore `affected_files` for verified tasks.
See the [verified profile catalog](../scripts/verified-profile-catalog.yaml).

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
A derived image from a repository-wide transformation runs in the unverified
group when its profile has no smoke check. Each paired rate
uses tasks graded in both stages for that model, including failed tests.
If the affected files yield no edit, the task contributes a baseline grade and
appears as skipped in the paired results. Its `coverage.json` records the
file-level outcomes. Preparation errors and missing grades produce a nonzero
exit status after the driver writes the reports. A selection with zero runnable
tasks also exits nonzero.

The summary links to raw Terminal-Bench results and NatGen manifests. Each
task's trial artifacts live under `<task-id>/<task-id>.1-of-1.<stage>-<model>/`
at the run root, holding `panes/`, `sessions/`, `commands.txt`, `results.json`,
and `run_metadata.json`. Console output for every invocation is appended to
`run.log`, and the merged Terminal-Bench aggregate is `results.json` with its
`run_metadata.json` beside it. Staged datasets and the Terminal-Bench scratch
directory live under `staging/<task-id>/` and are removed once the task
finishes. NatGen diffs and coverage reports are under `natgen/<task-id>/`.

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

The first-ten catalog excludes bundled TCPDF sources from the two voting
applications and bundled `skin/external/` assets from ChurchCRM. These are
task-specific globs relative to each selected source root. Supply an `exclude`
list in `--profiles` to override a task's list. The file-level decisions are in
`coverage.json`.

In addition to total preparation time, `time.csv` reports extraction,
transformation and overlay packaging, derived image build, and smoke validation
in seconds. Missing phase measurements are blank. A cache hit records zero for
the four avoided phases. The total preparation time still includes lookup,
artifact restoration, and staging. Each run's manifest records the underlying
unrounded measurements.

The benchmark retains variants accepted by the profile's smoke check on the
local Docker engine under `natgen-cache:<key>`, with evidence in
`runs/natgen-bench/.variant-cache/`. Reuse requires a matching runnable baseline
image digest, platform, transformation implementation, settings, and validation
inputs. Missing images and damaged evidence cause a rebuild. Each fresh run
performs its own TB trials. Use a fresh `--run-dir` and `--no-variant-cache` for
a cold measurement. Variants built without a smoke check are outside this cache.

Affected-file images go through preflight on every new run, including cache
hits. Resuming verifies the transformation recipe, baseline image, and the
preflight evidence for the saved NatGen image before accepting those grades.
Older checkpoints without matching evidence require a fresh run directory.
Their timing reports remain readable with the `time` subcommand.
