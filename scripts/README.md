# Benchmark scripts

## Export results by variant

Export the saved Terminal-Bench results for the latest run under `runs/baseline-8cve`.

```bash
.venv/bin/python scripts/natgen_bench.py descriptions export runs/baseline-8cve
```

The command writes `variant-results.csv` in the selected run directory. The CSV has one row per CVE, with separate `baseline`, `incomplete`, and `nodescription` columns. The final rows show the number of passed, failed, and selected tasks for each variant. Missing results and grading errors appear in the per-CVE rows.

Pass a timestamped run directory to export a specific run. Use `--output-dir` to write the CSV elsewhere.
