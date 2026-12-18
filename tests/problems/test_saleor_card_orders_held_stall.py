"""The TransactionItem stall always lets the PostgreSQL backend it paused run again.

The driver pauses one backend with ``kill -STOP`` so that a concurrent write lands last. A paused
backend holds its row locks until it runs again, so a driver that stops one and then dies wedges
every writer of that table -- in the production database the oracle is measuring, and in the
application the agent is being graded on. The shell's EXIT trap covers the shell exiting; it does
not cover the shell never running again, which is what a severed ``kubectl exec`` stream leaves.
"""

import shutil
import subprocess
import textwrap
import time

import pytest

from sregym.conductor.problems.apps.saleor.card_orders_held import WATCHDOG_S, StallTransactionWrites


class _App:
    namespace = "saleor"
    ADMIN_ROLE = "sregym"
    ADMIN_PASSWORD = "secret"
    DATABASE = "saleor"
    POSTGRES_STATEFULSET = "postgres"


def _state(pid: int) -> str:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return out.stdout.strip()


def test_the_pause_is_armed_with_a_watchdog_before_it_happens():
    script = StallTransactionWrites(_App(), not_before=1.0, deadline=2.0, receipt_last=("tok",)).script
    armed = script.index(f"sleep {WATCHDOG_S}; kill -CONT")
    assert armed < script.index("kill -STOP $STOPPED"), "the watchdog must be armed before the backend is paused"
    assert "trap" in script and "kill -CONT $STOPPED" in script
    assert 'test -n "$WD" && kill $WD' in script, "the watchdog is cancelled once the resume has happened"


def test_the_watchdog_outlasts_the_pause_and_not_the_exec():
    """0.8 s is what the scenario needs; 150 s is the exec's own timeout."""
    assert 0.8 < WATCHDOG_S < 150


@pytest.mark.skipif(not shutil.which("ps"), reason="needs ps to read a process state")
def test_a_watchdog_resumes_a_paused_process_after_its_shell_is_killed(tmp_path):
    """The idiom itself: a detached subshell survives its parent being killed outright."""
    pidfile = tmp_path / "pid"
    runner = textwrap.dedent(
        f"""
        sleep 60 &
        P=$!
        ( sleep 1; kill -CONT $P 2>/dev/null ) >/dev/null 2>&1 &
        kill -STOP $P
        echo $P > {pidfile}
        sleep 60
        """
    )
    shell = subprocess.Popen(["bash", "-c", runner])
    paused = None
    try:
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text().strip():
                paused = int(pidfile.read_text().strip())
                break
            time.sleep(0.05)
        assert paused is not None, "the test shell never reported the process it paused"
        assert _state(paused).startswith("T"), "the process should be stopped to begin with"

        shell.kill()  # the exec stream is severed: no EXIT trap, no resume, no further statements
        shell.wait(timeout=10)

        for _ in range(100):
            if not _state(paused).startswith("T"):
                break
            time.sleep(0.1)
        assert not _state(paused).startswith("T"), "the watchdog did not resume the paused process"
    finally:
        shell.kill()
        if paused is not None:
            subprocess.run(["kill", "-9", str(paused)], check=False)
