"""Runs one unittest file in its own process and prints the results as JSON.

Usage: python qa_runner.py <test_file>. The last line of output is QA_JSON:<json>.
"""
import importlib.util
import json
import sys
import traceback
import unittest


class _Collect(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.rows: list[dict] = []

    def _row(self, test, status, err=None):
        message = ""
        if err:
            message = "".join(traceback.format_exception_only(err[0], err[1])).strip()[:400]
        self.rows.append({
            "id": test.id().split(".")[-1],
            "doc": (test.shortDescription() or "").strip(),
            "status": status,
            "message": message,
        })

    def addSuccess(self, test):
        super().addSuccess(test)
        self._row(test, "pass")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._row(test, "fail", err)

    def addError(self, test, err):
        super().addError(test, err)
        self._row(test, "error", err)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._row(test, "skip")


def main(path: str) -> None:
    try:
        spec = importlib.util.spec_from_file_location("qa_acceptance", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        suite = unittest.defaultTestLoader.loadTestsFromModule(module)
    except BaseException:  # includes SystemExit raised by the test file itself
        print("QA_JSON:" + json.dumps({"load_error": traceback.format_exc()[-1500:]}))
        return
    result = _Collect()
    suite.run(result)
    not_testable = [line.split(":", 1)[1].strip() for line in (module.__doc__ or "").splitlines()
                    if line.strip().upper().startswith("NOT_TESTABLE:")]
    print("QA_JSON:" + json.dumps({"results": result.rows, "not_testable": not_testable}))


if __name__ == "__main__":
    main(sys.argv[1])
