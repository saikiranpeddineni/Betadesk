import os
import sys
import time
import subprocess
from datetime import datetime

log_file = os.path.abspath("scratch/final_standard_3_results.log")

def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def run_cmd(cmd, desc):
    log(f"STARTING: {desc} -> {cmd}")
    t0 = time.time()
    res = subprocess.run(cmd, shell=True, text=True, capture_output=True)
    elapsed = time.time() - t0
    log(f"FINISHED: {desc} in {elapsed:.1f}s (code: {res.returncode})")
    if res.stdout:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(res.stdout + "\n")
    if res.stderr:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write("[STDERR] " + res.stderr + "\n")
    if res.returncode != 0:
        log(f"ERROR in {desc}: return code {res.returncode}")
    return res

def main():
    log("=" * 80)
    log("AUTOMATED NIGHTLY BENCHMARK, COMMIT, PUSH & SHUTDOWN PIPELINE")
    log("=" * 80)

    # 1. Verify Nov 4 winning shorts integrity
    res_shorts = run_cmd(".venv\\Scripts\\python scratch/verify_winning_shorts_not_blocked.py", "Winning Shorts Verification")
    if res_shorts.returncode != 0:
        log("ABORTING PIPELINE: Winning shorts check failed!")
        return

    # 2. Run regression tests
    test_cmd = ".venv\\Scripts\\pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py backend/tests/test_strategies.py"
    res_test = run_cmd(test_cmd, "Pytest Suite")
    if res_test.returncode != 0:
        log("ABORTING PIPELINE: Unit tests failed!")
        return

    # 3. Run Standard 3 Backtest Benchmark Suite
    res_bench = run_cmd(".venv\\Scripts\\python scripts/run_standard_3_backtests.py", "Standard 3 Backtest Benchmark Suite")

    # 4. Git commit & push
    run_cmd("git add -u", "Git Add Tracked Files")
    commit_msg = "feat(backtest,orb,ui): restore structural runner protection, enrich UI stops/targets, and verify 3-backtest benchmark suite"
    run_cmd(f'git commit -m "{commit_msg}"', "Git Commit")
    run_cmd("git push origin feature/2026-10-26-macro-gate-fixes", "Git Push to Remote")

    # =============================================================================
    # [MODIFIED 2026-11-05]: Disable automatic laptop shutdown
    # ORIGINAL INTENT: The script was created to run backtests, commit, push, and
    #                  automatically shut down the laptop upon completion per a
    #                  one-time overnight run instruction ("once done shutdown the laptop").
    # REASON FOR CHANGE: User directive: Shutdown was intended only for that specific
    #                    single overnight session, not for regular/future executions.
    # SAFE ROLLBACK: The original code is preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # log("=" * 80)
    # log("ALL WORK COMPLETE! INITIATING SYSTEM SHUTDOWN IN 60 SECONDS...")
    # log("=" * 80)
    #
    # # 5. Initiate Windows shutdown as instructed by user
    # os.system("shutdown /s /t 60")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    log("=" * 80)
    log("ALL WORK COMPLETE! System shutdown disabled per user directive.")
    log("=" * 80)
    # =============================================================================

if __name__ == "__main__":
    main()
