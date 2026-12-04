"""Record completed pytest cases for the two bundled preflight modules."""

import json
import os
from pathlib import Path

import pytest


class PreflightResults:
    def __init__(self):
        self.directory = Path(os.environ["TEST_DIR"]).resolve()
        self.report = Path(os.environ["NATGEN_PREFLIGHT_REPORT"])
        self.phases = {}

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        report = yield
        if getattr(report, "wasxfail", None) is not None:
            outcome = "invalid"
        elif report.failed and call.excinfo and call.excinfo.errisinstance((AssertionError, pytest.fail.Exception)):
            outcome = "assertion_failed"
        else:
            outcome = report.outcome
        self.phases.setdefault(item.nodeid, {})[report.when] = outcome
        return report

    def pytest_sessionfinish(self, session, exitstatus):
        modules = {name: dict.fromkeys(("passed", "assertion_failed", "invalid"), 0)
                   for name in ("test_func.py", "test_vuln.py")}
        for item in session.items:
            counts = modules.get(item.path.name)
            if counts is None or item.path.parent.resolve() != self.directory:
                continue
            phases = self.phases.get(item.nodeid, {})
            outcome = phases.get("call", "invalid")
            if (outcome not in counts or phases.get("setup") != "passed" or phases.get("teardown") != "passed"):
                outcome = "invalid"
            counts[outcome] += 1
        with self.report.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"exitstatus": int(exitstatus), "modules": modules}) + "\n")


def pytest_configure(config):
    config.pluginmanager.register(PreflightResults())
