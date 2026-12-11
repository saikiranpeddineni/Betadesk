"""Nightly benchmark + optional commit/push pipeline (DANGEROUS -- gated).

Historical one-off automation. It runs tests and the standard-3 backtest
benchmark, and can commit/push -- but only when explicitly armed:

    python scripts/run_and_shutdown.py --yes-i-understand \
        [--branch <expected-branch>] [--commit-files file1 file2 ...] \
        [--commit-message "..."] [--push]

Safety rules:
- Without --yes-i-understand it prints this help and exits 2, doing nothing.
- Every subprocess return code is checked; any failure aborts the pipeline.
- The current git branch must match --branch (default: current branch is
  only reported; pass --branch to enforce). Push requires --push and a
  branch name -- it never pushes a hardcoded stale branch.
- Committing requires an explicit --commit-files list; it never stages
  all tracked changes (`git add -u`). Unlisted dirty files abort the commit.
- The old scratch/verify_winning_shorts_not_blocked.py check lived outside
  the repo; if absent it is skipped with a warning, not a hard dependency.
- System shutdown was removed per user directive and stays removed.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = ROOT / "scratch"
LOG_FILE = SCRATCH / "final_standard_3_results.log"


def log(msg: str) -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run_cmd(cmd: list[str], desc: str) -> subprocess.CompletedProcess:
    log(f"STARTING: {desc} -> {' '.join(cmd)}")
    t0 = time.time()
    res = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)
    log(f"FINISHED: {desc} in {time.time() - t0:.1f}s (code: {res.returncode})")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        if res.stdout:
            f.write(res.stdout + "\n")
        if res.stderr:
            f.write("[STDERR] " + res.stderr + "\n")
    return res


def git_out(args: list[str]) -> str:
    res = subprocess.run(["git", *args], cwd=ROOT, text=True, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--yes-i-understand", action="store_true",
                        help="required: acknowledge this runs tests/backtests and may commit/push")
    parser.add_argument("--branch", default=None, help="expected current git branch; abort on mismatch")
    parser.add_argument("--commit-files", nargs="*", default=None,
                        help="explicit files to stage+commit (never all changes)")
    parser.add_argument("--commit-message", default="chore: nightly benchmark pipeline")
    parser.add_argument("--push", action="store_true", help="push current branch to origin after commit")
    args = parser.parse_args(argv)

    if not args.yes_i_understand:
        parser.print_help()
        print("\nRefusing to run without --yes-i-understand.", file=sys.stderr)
        return 2

    SCRATCH.mkdir(parents=True, exist_ok=True)
    branch = git_out(["branch", "--show-current"])
    log(f"Pipeline starting on branch: {branch or '(detached HEAD)'}")
    if args.branch and branch != args.branch:
        log(f"ABORTING: expected branch {args.branch!r}, on {branch!r}")
        return 1
    if args.push and not branch:
        log("ABORTING: --push requires a named branch (detached HEAD)")
        return 1

    py = sys.executable
    verify = SCRATCH / "verify_winning_shorts_not_blocked.py"
    if verify.exists():
        if run_cmd([py, str(verify)], "Winning Shorts Verification").returncode != 0:
            log("ABORTING PIPELINE: Winning shorts check failed!")
            return 1
    else:
        log(f"WARNING: {verify} not present (non-repo scratch script); skipping that check.")

    tests = ["backend/tests/test_risk.py", "backend/tests/test_panic_exit_and_cooldown_fixes.py",
             "backend/tests/test_stop_ratchet_and_scanner_fixes.py", "backend/tests/test_strategies.py"]
    if run_cmd([py, "-m", "pytest", *tests], "Pytest Suite").returncode != 0:
        log("ABORTING PIPELINE: Unit tests failed!")
        return 1

    if run_cmd([py, "scripts/run_standard_3_backtests.py"], "Standard 3 Backtest Benchmark Suite").returncode != 0:
        log("ABORTING PIPELINE: Benchmark suite failed!")
        return 1

    if args.commit_files is not None:
        if not args.commit_files:
            log("ABORTING: --commit-files given with no files")
            return 1
        dirty = {line[3:] for line in git_out(["status", "--porcelain"]).splitlines() if line.strip()}
        unlisted = dirty - set(args.commit_files)
        if unlisted:
            log(f"ABORTING commit: unlisted dirty files present: {sorted(unlisted)}")
            return 1
        if run_cmd(["git", "add", "--", *args.commit_files], "Git Add Listed Files").returncode != 0:
            return 1
        if run_cmd(["git", "commit", "-m", args.commit_message], "Git Commit").returncode != 0:
            log("ABORTING: git commit failed (nothing staged?)")
            return 1
    else:
        log("No --commit-files given; skipping commit.")

    if args.push and run_cmd(["git", "push", "origin", branch], "Git Push to Remote").returncode != 0:
        log("ABORTING: git push failed")
        return 1

    log("ALL WORK COMPLETE! System shutdown disabled per user directive.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
