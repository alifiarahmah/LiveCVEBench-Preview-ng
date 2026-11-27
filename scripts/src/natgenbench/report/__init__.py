"""Run reports: summary.md, results.csv, time.csv, and suite timing comparisons."""

from .results import read_results, selection_summary, write_reports

__all__ = ["read_results", "selection_summary", "write_reports"]
