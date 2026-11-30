# Local OpenCode and NatGen experiment

Compare OpenCode on each task’s original and NatGen-transformed Docker images using the same reviewed functional checks. Grades measure normal application behavior.

## Latest run

The ten-task GPT‑6.1‑Sol run `20261130t033013.755445z` has one completed pair in this snapshot. `cve-2025-10116` passed all 13 functional checks on both images.

Its NatGen image was marked `built-unverified` because it built successfully and had no configured pre-trial smoke check. The functional tests still ran.

## Quick start

From the repository root, with `uv`, Git, a C/C++ compiler, and Docker Compose available:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python scripts/setup.py
```

Set `OPENROUTER_API_KEY` in the repository root’s `.env` file, then run the three-task comparison:

```bash
.venv/bin/python scripts/natgen_bench.py \
  --first-ten-verified --model gpt-6.1-sol \
  --task cve-2025-10116 --task cve-2025-10162 --task cve-2025-10357
```

Add `--dry-run` to preview the three tasks and up to six trials without making model calls.

## Results

The benchmark prints its run directory under `runs/natgen-bench/`. Open `time.csv` for timings, `summary.md` for paired results, and `results.csv` for per-task grades. `time.csv` updates as tasks finish. The summary and grades are written when the run exits.

See the [benchmark guide](docs/natgen-bench.md) for advanced options.
