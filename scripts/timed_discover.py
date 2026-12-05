"""Timed full-suite discovery: per-test durations for the test-suite review.

Runs ``unittest`` discovery over ``tests/`` the same way
``python -m unittest discover -s tests`` does, and additionally records how
long every test took.  The JSON report is the data behind suite-size
decisions: slowest tests, per-file test time vs. fixture overhead, skip
reasons.  Several test modules import ``tests.*``, ``scripts`` or ``evals``,
so the repository root is put on ``sys.path`` first (a plain script run
would put ``scripts/`` there instead and those imports would fail).

    PYTHONPATH=src python -B scripts/timed_discover.py
    PYTHONPATH=src python -B scripts/timed_discover.py -p "test_d9*.py"
    PYTHONPATH=src python -B scripts/timed_discover.py --out .dsh_tmp/timed.json

The report holds data only: test ids, statuses, seconds, and the last lines
of a failure traceback.  Nothing here changes which tests run or what they
assert.  Exit status is 0 only when no test failed or errored.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import unittest
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# Tests and their fixtures assume the working directory is v2/.
os.chdir(REPO)
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

# Bound once: a test that patches ``time.perf_counter`` must not distort the
# timing of everything that runs after it.
_clock = time.perf_counter

_TRACE_TAIL_LINES = 12


class TimedResult(unittest.TextTestResult):
    """``TextTestResult`` that stamps the start of every test.

    ``startTest`` / ``stopTest`` bracket the whole test, ``setUp`` and
    ``tearDown`` included - the wall time the suite actually pays for it.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.records: list[dict] = []
        self._started_at: dict[str, float] = {}
        self._status: dict[str, str] = {}
        self._tracebacks: dict[str, str] = {}

    # -- timing ---------------------------------------------------------
    def startTest(self, test) -> None:
        self._started_at[test.id()] = _clock()
        super().startTest(test)

    def stopTest(self, test) -> None:
        seconds = None
        started = self._started_at.pop(test.id(), None)
        if started is not None:
            seconds = _clock() - started
        status = self._status.get(test.id(), "pass")
        self.records.append(
            {
                "id": test.id(),
                "file": _file_of(test),
                "status": status,
                "seconds": seconds,
                "started": None if started is None else started - self._origin,
                "detail": self._tracebacks.get(test.id()),
            }
        )
        super().stopTest(test)

    # -- status ---------------------------------------------------------
    def addError(self, test, err) -> None:
        self._mark(test, "error", err)
        super().addError(test, err)

    def addFailure(self, test, err) -> None:
        self._mark(test, "failure", err)
        super().addFailure(test, err)

    def addSubTest(self, test, subtest, err) -> None:
        if err is not None:
            kind = "failure" if issubclass(err[0], test.failureException) else "error"
            self._mark(test, kind, err)
        super().addSubTest(test, subtest, err)

    def addSkip(self, test, reason) -> None:
        self._status[test.id()] = "skip"
        self._tracebacks[test.id()] = str(reason)
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err) -> None:
        self._status[test.id()] = "expected_failure"
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test) -> None:
        self._status[test.id()] = "unexpected_success"
        super().addUnexpectedSuccess(test)

    def _mark(self, test, status: str, err) -> None:
        self._status[test.id()] = status
        lines = self._exc_info_to_string(err, test).splitlines()
        self._tracebacks[test.id()] = "\n".join(lines[-_TRACE_TAIL_LINES:])

    _origin = 0.0


def _file_of(test) -> str:
    """Map a test object to ``tests/<module path>.py``.

    Module / class fixture failures arrive as ``_ErrorHolder`` objects and
    broken imports as ``unittest.loader._FailedTest``; for those the module
    name is the last component of the test id.
    """

    module = type(test).__module__
    if module.startswith("unittest."):
        parts = test.id().split(".")
        if len(parts) >= 2 and module == "unittest.loader":
            module = parts[-1]
        else:
            module = parts[-2] if len(parts) >= 2 else module
    return f"tests/{module.replace('.', '/')}.py"


def _file_summary(records: list[dict]) -> dict[str, dict]:
    """Per-file test time, span and fixture overhead.

    ``body`` is the summed test time; ``span`` is first test start to last
    test end; ``overhead`` is the difference - module/class fixtures and the
    gaps between tests.  Tests that never finished (a crashed run) have no
    duration and are counted but not timed.
    """

    timed: dict[str, list[dict]] = defaultdict(list)
    counts: Counter[str] = Counter()
    failed: Counter[str] = Counter()
    for record in records:
        counts[record["file"]] += 1
        if record["status"] in {"failure", "error", "unexpected_success"}:
            failed[record["file"]] += 1
        if record["seconds"] is not None and record["started"] is not None:
            timed[record["file"]].append(record)
    summary: dict[str, dict] = {}
    for file in sorted(counts):
        runs = timed[file]
        body = sum(run["seconds"] for run in runs)
        span = (
            max(run["started"] + run["seconds"] for run in runs) - min(run["started"] for run in runs)
            if runs
            else 0.0
        )
        summary[file] = {
            "tests": counts[file],
            "timed": len(runs),
            "failed": failed[file],
            "skipped": sum(1 for record in records if record["file"] == file and record["status"] == "skip"),
            "body": round(body, 4),
            "span": round(span, 4),
            "overhead": round(span - body, 4),
        }
    return summary


def _print_summary(report: dict, top: int) -> None:
    counts = report["counts"]
    print(
        f"tests={counts['total']} pass={counts['pass']} failure={counts['failure']} "
        f"error={counts['error']} skip={counts['skip']} "
        f"expected_failure={counts['expected_failure']} "
        f"unexpected_success={counts['unexpected_success']} "
        f"wall={report['wall_seconds']:.1f}s"
    )
    if not report["records"]:
        return
    files = report["files"]
    print(f"\nfiles: {len(files)}  (body = summed test time, overhead = span - body)")
    ranked = sorted(files.items(), key=lambda item: item[1]["body"], reverse=True)
    for name, item in ranked[:top]:
        print(
            f"{item['body']:9.1f}s body {item['overhead']:8.1f}s overhead "
            f"{item['tests']:4d} tests  {name}"
        )
    print(f"\nslowest {top} tests:")
    slowest = sorted(
        (record for record in report["records"] if record["seconds"] is not None),
        key=lambda record: record["seconds"],
        reverse=True,
    )
    for record in slowest[:top]:
        print(f"{record['seconds']:9.2f}s  {record['status']:<8} {record['id']}")
    reasons = Counter(
        record["detail"] for record in report["records"] if record["status"] == "skip"
    )
    if reasons:
        print(f"\nskip reasons ({sum(reasons.values())}):")
        for reason, count in reasons.most_common(top):
            print(f"{count:4d}  {reason}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "-p", "--pattern", default="test*.py",
        help="glob for test files (default: test*.py, i.e. the whole suite)",
    )
    parser.add_argument(
        "--out", type=Path,
        default=REPO / ".dsh_tmp" / "timed-discover" / f"{datetime.now():%Y%m%d-%H%M%S}.json",
        help="report path (default: .dsh_tmp/timed-discover/<timestamp>.json)",
    )
    parser.add_argument("--top", type=int, default=40, help="list length (default 40)")
    arguments = parser.parse_args(argv)

    suite = unittest.defaultTestLoader.discover(
        "tests", pattern=arguments.pattern, top_level_dir="tests",
    )
    with open(os.devnull, "w") as sink:
        result = TimedResult(sink, descriptions=False, verbosity=0)
        wall_started = _clock()
        TimedResult._origin = wall_started
        interrupted = False
        try:
            suite(result)
        except KeyboardInterrupt:
            interrupted = True
        wall = _clock() - wall_started

    statuses = Counter(record["status"] for record in result.records)
    failed = statuses["failure"] + statuses["error"]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.version.split()[0],
        "pattern": arguments.pattern,
        "interrupted": interrupted,
        "counts": {
            "total": result.testsRun,
            "pass": statuses["pass"],
            "failure": statuses["failure"],
            "error": statuses["error"],
            "skip": statuses["skip"],
            "expected_failure": statuses["expected_failure"],
            "unexpected_success": statuses["unexpected_success"],
        },
        "wall_seconds": round(wall, 3),
        "files": _file_summary(result.records),
        "records": result.records,
    }
    arguments.out.parent.mkdir(parents=True, exist_ok=True)
    arguments.out.write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    _print_summary(report, arguments.top)
    print(f"\nreport: {arguments.out}")
    return 1 if failed or interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
