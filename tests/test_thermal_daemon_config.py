"""The shipped config file and the compiled-in defaults must agree, exactly.

THE CLAIM THIS PINS. The daemon states, at _DEFAULTS, that "the shipped
default config file states (a pinned test holds the two identical)" the
same numbers it compiles in. That claim was made in the parent project and
arrived here without the test behind it; these are that test.

WHY IT MATTERS MORE THAN IT LOOKS. init_config() refuses a bad file LOUDLY
and runs the defaults instead — so if the shipped file and the defaults ever
drift, the host runs one set of numbers while the file on disk documents
another, and the operator reads the file. A silent disagreement here is the
exact fiction the config validator exists to refuse, one level up.

It also guards the ADDITION of a tunable: a new key compiled in without a
line in the shipped file (or vice versa) fails here, at import, rather than
on a host.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_DAEMON = _ROOT / "thermal" / "bin" / "system-thermal-daemon.py"
_CONF = _ROOT / "thermal" / "config" / "system-thermal-daemon.conf"


def _load():
    spec = importlib.util.spec_from_file_location(
        "system_thermal_daemon_config", _DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def daemon():
    return _load()


def test_the_shipped_config_exists_where_the_installer_looks(daemon):
    assert _CONF.is_file(), f"stage 40 installs {_CONF.name}; it is missing"


def test_the_shipped_config_parses_with_no_problems(daemon):
    """An unknown key, a typo or a key in the wrong section is a PROBLEM,
    not a shrug — and the file we ship must not contain one."""
    values, problems = daemon.read_config(str(_CONF))
    assert problems == [], f"shipped config has parse problems: {problems}"
    assert values, "shipped config parsed to nothing"


def test_the_shipped_config_passes_its_own_validator(daemon):
    """Whatever install_config() would refuse on a host, it must not refuse
    on the file this repo ships."""
    values, _ = daemon.read_config(str(_CONF))
    merged = daemon.merge_config(values)
    assert daemon.config_problems(merged) == []


def test_the_shipped_config_states_every_tunable(daemon):
    """No key may be compiled in but absent from the file: an operator
    reading the file would believe the daemon has no such knob."""
    values, _ = daemon.read_config(str(_CONF))
    for scope, defaults in daemon._DEFAULTS.items():
        missing = set(defaults) - set(values.get(scope, {}))
        assert not missing, (
            f"[{scope}] compiled in but absent from the file: {missing}")


def test_the_shipped_config_is_byte_for_byte_the_compiled_defaults(daemon):
    """THE PINNED CLAIM: a missing or refused file changes nothing, because
    the file states exactly what the defaults are."""
    values, _ = daemon.read_config(str(_CONF))
    merged = daemon.merge_config(values)
    disagreements = []
    for scope, defaults in daemon._DEFAULTS.items():
        for key, default in defaults.items():
            got = merged[scope][key]
            same = (list(got) == list(default)
                    if isinstance(default, (list, tuple))
                    else got == default)
            if not same:
                disagreements.append(
                    f"{scope}.{key}: file={got!r} compiled={default!r}")
    assert not disagreements, (
        "the shipped config and the compiled defaults have drifted:\n  "
        + "\n  ".join(disagreements))


def test_a_missing_config_runs_the_defaults_and_never_raises(daemon, tmp_path):
    """The daemon must not be stoppable by its own config file."""
    line = daemon.init_config(str(tmp_path / "absent.conf"))
    assert "compiled-in defaults" in line


def test_a_refused_config_falls_back_to_the_defaults_loudly(daemon, tmp_path):
    """A floor of zero is the one value that could stop a fan. It must be
    refused, named, and replaced by the defaults — not applied."""
    bad = tmp_path / "bad.conf"
    bad.write_text("[dock]\nfloor_duty = 0\n")
    line = daemon.init_config(str(bad))
    assert "CONFIG REFUSED" in line
    assert daemon.FLOOR_DUTY > 0
