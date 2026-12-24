"""
Run every automated test suite, the same way locally and in CI.

Each suite is a standalone script that prints PASS/FAIL per check and exits
non-zero on failure. This runs them one after another and fails if any fail.

Needs the isolated test database (docker-compose.test.yml) migrated to head.
Every suite imports testenv first, so none of them can read the real .env or
reach anything outside this machine.

Live scripts that talk to real services (test_deepseek.py, test_tts.py,
test_conversation_engine.py, test_infra_connection.py) are deliberately not
listed. They skip unless ALLOW_LIVE_CALLS=1 is set by hand.

    python run_tests.py              # all suites
    python run_tests.py vasool       # only suites whose name contains "vasool"
"""

import os
import subprocess
import sys
import time

SUITES = [
    "test_reminder_timekeeping.py",
    "test_reminder_intents.py",
    "test_reminder_engine.py",
    "test_reminder_whatsapp.py",
    "test_tap_replies.py",
    "test_whatsapp_resolver.py",
    "test_reminder_voice.py",
    "test_vasool.py",
    "test_tenancy_guards.py",
    "test_tenancy_integration.py",
    "test_agent_config.py",
    "test_plan_limits.py",
    "test_call_style.py",
    "test_instruction_builder.py",
    "test_sales_foundation.py",
    "test_sales_pipeline.py",
    "test_sales_phase2.py",
    "test_sales_campaigns.py",
    "test_sales_leads.py",
    "test_sales_automation.py",
    "test_sales_safety.py",
    "test_sales_e2e.py",
    "test_sales_security.py",
]


def main() -> int:
    # A Windows console may not know every character a suite prints (Tamil, box
    # lines). Show a '?' there; never crash while reporting a failure.
    sys.stdout.reconfigure(errors="replace")
    wanted = sys.argv[1:]
    here = os.path.dirname(os.path.abspath(__file__))
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    env.pop("ALLOW_LIVE_CALLS", None)

    failed = []
    ran = 0
    for suite in SUITES:
        if wanted and not any(w in suite for w in wanted):
            continue
        ran += 1
        if not os.path.exists(os.path.join(here, suite)):
            print(f"MISSING  {suite}")
            failed.append(suite)
            continue
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, suite], cwd=here, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        took = time.monotonic() - started
        summary = next(
            (line.strip() for line in reversed(result.stdout.splitlines())
             if "passed" in line or "failed" in line),
            "",
        )
        status = "ok  " if result.returncode == 0 else "FAIL"
        print(f"{status}  {suite:34} {took:5.1f}s  {summary}")
        if result.returncode != 0:
            failed.append(suite)
            print(result.stdout[-4000:])
            print(result.stderr[-4000:])

    print()
    # Running nothing is not passing. A mistyped filter, or an emptied SUITES
    # list, must fail loudly rather than print "All suites passed."
    if ran == 0:
        print(f"No suite matched {wanted or 'the list'}. Nothing was tested.")
        return 1
    if failed:
        print(f"{len(failed)} suite(s) failed: {', '.join(failed)}")
        return 1
    print("All suites passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
