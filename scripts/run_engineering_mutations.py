"""Small, explicit mutation experiment, not a claim of full mutation coverage.

Only disposable source copies are mutated. Each unmodified target must pass;
a mutation is detected only by an assertion failure, not by a crash, timeout,
missing import, compilation error or missing test.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TEST_MODULE = "test_v16106_engineering_audit.EngineeringInvariantTests"
CASES = (
    ("lost-small-edit", "report_storage.py",
     "and left == right", "and abs(left - right) <= 0.000001",
     "test_small_manual_change_is_preserved_and_protected"),
    ("lost-manual-provenance", "reports_ui.py",
     'if isinstance(meta, dict) and not meta.get("is_manual", 1):',
     'if False and isinstance(meta, dict) and not meta.get("is_manual", 1):',
     "test_template_edit_before_first_autosave_is_manual"),
    ("infinite-backup-retry", "paths.py",
     "elif now >= deadline:", "elif False:",
     "test_snapshot_stall_is_bounded"),
    ("manual-overwrite", "mass_apply_logic.py",
     'if existing and int(existing["is_manual"] or 0) and not inputs["override_manual"]:',
     'if existing and False:',
     "test_manual_row_cannot_be_overwritten_without_consent"),
    ("missing-payer", "exporters.py",
     'for payer in (OWNER_PAYER_TYPE, "Наниматели")]',
     'for payer in (OWNER_PAYER_TYPE, "Наниматели") if payer != "Наниматели"]',
     "test_both_financial_payers_and_numbered_headers_in_all_formats"),
)


def run_test(directory, test):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join((str(directory), str(directory / "tests"))))
    return subprocess.run([sys.executable, "-m", "unittest", "-v", f"{TEST_MODULE}.{test}"],
                          cwd=directory, env=env, text=True, encoding="utf-8",
                          errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=120, check=False)


def exercise_case(case):
    label, filename, before, after, test = case
    with TemporaryDirectory(ignore_cleanup_errors=True) as name:
        directory = Path(name)
        for folder in ("src", "tests"):
            shutil.copytree(ROOT / folder, directory / folder,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        target = directory / "src" / "uk728" / filename
        source = target.read_text(encoding="utf-8")
        if source.count(before) != 1:
            raise ValueError(f"{label}: mutation anchor is missing or ambiguous")
        baseline = run_test(directory, test)
        if baseline.returncode != 0 or "Ran 1 test" not in baseline.stdout:
            raise RuntimeError(f"{label}: baseline failed\n{baseline.stdout}")
        mutated = source.replace(before, after, 1)
        compile(mutated, str(target), "exec")
        target.write_text(mutated, encoding="utf-8")
        result = run_test(directory, test)
        detected = (result.returncode != 0 and "Ran 1 test" in result.stdout
                    and f"FAIL: {test}" in result.stdout and "ERROR:" not in result.stdout)
        print(f"Mutation {label}: {'detected' if detected else 'not certified'}", flush=True)
        if not detected:
            print(result.stdout, flush=True)
        return detected


def main():
    results = [exercise_case(case) for case in CASES]
    print(f"Targeted mutations detected: {sum(results)}/{len(results)}", flush=True)
    return int(not all(results))


if __name__ == "__main__":
    sys.exit(main())
