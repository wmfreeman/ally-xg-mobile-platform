"""The guard script and the daemon must not hold two different calibrations.

thermal-guard.sh reads its thresholds from the daemon's status socket, so
at runtime there is one copy. But it also carries COMPILED-IN FALLBACKS
for the case where the daemon cannot be reached — and a fallback that
drifts from the daemon is the same class of bug as a comment that
outlives the thing it described: two sources, one of them silently stale,
and nothing that notices.

This file is the thing that notices. It reads the shell script as text
and compares its defaults to GUARD_INFERENCE.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_DAEMON = _ROOT / "thermal" / "bin" / "system-thermal-daemon.py"
_GUARD = _ROOT / "bin" / "thermal-guard.sh"


def _load():
    spec = importlib.util.spec_from_file_location(
        "system_thermal_daemon_guard", _DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def daemon():
    return _load()


@pytest.fixture()
def guard_defaults():
    """The `PAUSE=..; RESUME=..; CEIL=..; POLL=..; MAXWAIT=..` line."""
    text = _GUARD.read_text()
    m = re.search(
        r"^PAUSE=(?P<pause>\d+);\s*RESUME=(?P<resume>\d+);\s*"
        r"CEIL=(?P<ceil>\d+);\s*POLL=(?P<poll>[\d.]+);\s*"
        r"MAXWAIT=(?P<maxwait>\d+)",
        text, re.M)
    assert m, "could not find the guard's default threshold line"
    return {k: float(v) for k, v in m.groupdict().items()}


def test_the_guard_script_exists_and_is_executable():
    assert _GUARD.is_file()
    assert _GUARD.stat().st_mode & 0o111, "the guard must be executable"


def test_the_guard_defaults_match_the_daemons_inference_thresholds(
        daemon, guard_defaults):
    """One calibration, stated twice, held identical by this test."""
    g = daemon.GUARD_INFERENCE
    assert guard_defaults["pause"] == g["pause_edge_c"]
    assert guard_defaults["resume"] == g["resume_edge_c"]
    assert guard_defaults["ceil"] == g["ceiling_junction_c"]
    assert guard_defaults["maxwait"] == g["max_wait_s"]


def test_the_guard_still_gates_on_edge_not_junction():
    """FINDINGS s4: junction moves 30C in half a second, so it cannot be
    a control signal. If this ever flips, the guard will resume straight
    back into full load."""
    text = _GUARD.read_text()
    assert "temp1_input" in text, "the edge channel must be the gate"
    assert "gate on EDGE" in text


def test_the_guard_fails_closed_on_a_missing_sensor():
    """A tool whose purpose is guarding must not run a job unguarded
    because its sensor vanished. The repo and the running host disagreed
    about this for seven weeks; this is the agreement."""
    text = _GUARD.read_text()
    assert "fail closed" in text
    assert "running UNGUARDED" not in text, \
        "the fail-open sensor path must not come back"
    assert text.count("exit 2") >= 2, \
        "both sensor preconditions must refuse to start"


def test_the_guard_is_armed_by_the_inference_profile_only():
    text = _GUARD.read_text()
    assert "inference" in text
    assert "NOT GUARDING" in text, \
        "declining to guard must be announced, loudly, not silently"
