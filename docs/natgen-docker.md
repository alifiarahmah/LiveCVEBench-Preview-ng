# Run NatGen against Docker tasks

Run the commands from the repository root with the NatGen virtual environment
active. The Docker runner uses the same parser and Python packages as
`scripts/natgen_bench.py transform`, plus PyYAML. Use a Docker builder that shares
the local Docker image store.

The adapter applies five NatGen rewrite families in source byte ranges and
checks each candidate with the bundled tree-sitter grammar. Run
`python scripts/setup.py` to rebuild the parser when adding TypeScript support.
For C sources with preprocessor-dependent syntax, the adapter can edit a
cleanly parsed function if all surrounding parser diagnostics retain their
original locations after accounting for the edit. The manifest records this
as `clean_functions`. Compilation remains a separate check.

```bash
source .venv/bin/activate
uv pip install --python .venv/bin/python PyYAML
python scripts/natgen_bench.py docker --discover-only
```

Discovery reads task profiles without pulling images or starting containers.
Without `--dataset`, the runner uses `tasks/LiveCVEBench-verified`. For the
verified suite and its supported subset, NatGen transforms only the exact paths
listed in the bundled catalog's `affected_files`. Use `--profiles` to override
other settings, such as `rebuild` or `exclude`. Tasks without a catalog file list
report `configuration-needed`. CVE tasks in other datasets can supply their
`affected_files` through `--profiles`.
See the [verified profile catalog](../scripts/verified-profile-catalog.yaml).

Select a task and extract its changes for review.

```bash
python scripts/natgen_bench.py docker --task TASK_DIRECTORY --transform-only
```

Omit `--transform-only` to build the derived image. Omit `--task` to process
the dataset sequentially. The default order is `block_swap`, `operand_swap`, `for_while`,
`confusion_remove`, and `dead_code_insert`. Repeat
`--transform` to choose an explicit sequence, such as
`--transform operand_swap --transform block_swap`. A parseable transformation
can still change behavior.

## Scan the application repository

For non-CVE tasks outside verified datasets, use `--repository-source` to
attempt all five transformations throughout the application repository,
including application tests. Set `source_roots` to the repository directory
inside the image. Paths such as `/app` come from the image filesystem.

```yaml
my-python-task:
  source_roots: [/app]
  include_dirs: [/app/vendor/my-package]
  exclude: ["src/generated/*"]
```

```bash
python scripts/natgen_bench.py docker --task my-python-task \
  --profiles profiles.yaml --repository-source --transform-only
```

Dependency and generated directories are normally excluded. List individual
subtrees in `include_dirs` to opt them in. To keep an opt-in precise, nested
dependency or generated directories need their own entry. The `exclude` globs
still apply relative to each source root.

Open `coverage.json` beside the task manifest for the outcome and applied
transformations of every file the scan found. Unsupported types, large or
unparseable files, and exclusions have skip reasons. Files with no applicable
edit are marked unchanged. Each reviewed path records an outcome for each
requested family in `attempts`. A family that does not apply to a language or
file is omitted: the file still counts as covered when another family changes
it, and a file where no family applies is left unchanged. Only missing or
excluded reviewed paths block the build. Exact paths opt in to dependency and
generated directories, subject to explicit exclusions, regular-file checks, and
an 8 MiB size limit. Only changed files appear in the diff and overlay.
Repeat `--transform` to override the default set.

## Configure Docker and rebuilds

The runner extracts from a stopped container. It looks first in the image's
working directory, then looks for a single supported source directory among
common application paths when `source_roots` is unset. On ambiguous images,
set `source_roots` in a YAML profile keyed by the task directory name.

```yaml
my-python-task:
  source_roots: [/app/src]
  exclude: ["generated/*"]
  rebuild: []
  smoke: [/usr/local/bin/python, /app/check_functionality.py]
```

Pass the profile with `--profiles path/to/profiles.yaml`. For compiled
applications, replace `rebuild: []` with the build command as an argument list
and optionally set `rebuild_workdir` to an absolute image directory. An empty
list confirms that the selected files are loaded directly by the application.
Set `service` to select an application service in Compose or `image` to use
an already available local image. These overrides are useful when the original
Dockerfile needs network access to build. The runner disables networking for
Docker build steps and smoke containers.

The runner builds the application image selected from Compose. Its smoke
check runs that image on its own. Applications that need a database or another
service need separate functional validation of the derived image.

For a configured `smoke` command, both images must exit successfully and
produce the same stdout. Use a self-contained functional check with an
absolute executable path. Each run stores a summary and per-task manifests,
diffs, and Docker logs beneath `runs/natgen`. The manifest records the
derived image tag, if built. A `built-unverified` image still needs functional
validation. If the runner reports `configuration-needed`, use its reason to
decide what to add to the profile.

PHP operand swaps copy the operands from syntax-tree byte ranges. The local
renamer supports simple function and method bodies where it can identify a
local assignment and its uses. It preserves the dollar prefix and skips
parameters, superglobals, and functions with dynamic binding or reflection.
The adapter skips PHP block swaps and loop rewrites, and C/C++ renames, block
swaps, and loop rewrites. C/C++ comparison swaps skip preprocessor regions and
names defined as macros in the source file. Coverage records which files
actually received an edit.

Run the transformation, timing, and cache regression tests from the repository
root with `PYTHONPATH=scripts/src .venv/bin/python -m unittest discover -s scripts/tests`.
