"""tests/test_thermal_daemon_ladder.py — the stepped descent, offline,
ON BOTH LADDERS.

THE INCIDENT THIS FILE EXISTS FOR. 2026-08-10, glados-thermal.service
MainPID 433164: quiet GRANTED at 03:31, a correct re-arm at 03:37 on
edge 46.0C, and then TEN HOURS at maximum — every tick logging "no
engine running, card cool, sensor readable" — because descent only
existed as a socket verb and nothing sends one. The regression test at
the bottom replays it and asserts the daemon now walks back down by
itself in minutes.

SINCE 2026-08-13 THERE ARE TWO LADDERS, one per cooling surface: `ally`
(cpu_fan + gpu_fan, two fans on one package, driven by CPU Tctl) and
`dock` (the XG Mobile fan, driven by the eGPU's own signals). They are
two instances of ONE piece of machinery, so almost every test in this
file is parameterised over both: whatever the gates do, they must do on
either surface, against that surface's own control temperature. A test
that passes on one ladder and not the other is a test that found the
parameterisation leaking.

Everything here is deterministic: the clock is a number the test
advances (govern() takes `t`; handle()/status() read daemon.now, which
is monkeypatched), and the temperature source is the facts dict the
governor is handed. No hardware, no sleeps, no real time — the same
seams the daemon's main loop uses, driven synthetically.

The operator's stated worry is OSCILLATION: a fan that hunts across a
threshold is worse than a fan that is merely loud. Those tests are the
important ones. The design answers with four gates (interlock,
threshold-minus-hysteresis, stability window, dwell-with-backoff), and
each test here removes all but one to show that gate holding alone.

Since FINDINGS s13 there is also gate ZERO: the closed loop. The daemon
reads back what the fans actually do (Ally tachometers, dock byte[9])
and a fan that is not obeying escalates and blocks all descent — those
tests live in their own section below.
"""
from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_DAEMON = _ROOT / "thermal" / "bin" / "system-thermal-daemon.py"


def _load():
    spec = importlib.util.spec_from_file_location(
        "system_thermal_daemon_ladder", _DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def daemon():
    return _load()


@pytest.fixture(params=["ally", "dock"])
def surface(request):
    """Every gate, on every cooling surface. The parameterisation IS the
    assertion that the machinery is shared: one implementation, two
    instances, and no test may pass because of which one it got."""
    return request.param


@pytest.fixture()
def world(daemon, tmp_path, monkeypatch):
    """A synthetic /proc and /sys, for the tests that go through handle()
    and therefore through the real interlock()."""
    proc = tmp_path / "proc"
    proc.mkdir()
    pci = tmp_path / "pci"
    pci.mkdir()
    monkeypatch.setattr(daemon, "PROC_ROOT", str(proc))
    monkeypatch.setattr(daemon, "PCI_ROOT", str(pci))
    monkeypatch.setattr(daemon, "HWMON_ROOT", str(tmp_path / "hwmon"))

    def add_card(*, edge=None, junction=None):
        node = pci / daemon.EGPU_PCI / "hwmon" / "hwmon8"
        node.mkdir(parents=True)
        (node / "name").write_text("amdgpu\n")
        n = 1
        for label, val in (("edge", edge), ("junction", junction)):
            if val is not None:
                (node / f"temp{n}_label").write_text(f"{label}\n")
                (node / f"temp{n}_input").write_text(f"{int(val * 1000)}\n")
                n += 1
        return node

    def add_process(pid, comm):
        d = proc / str(pid)
        d.mkdir()
        (d / "comm").write_text(f"{comm}\n")

    def add_cpu(tctl=33.0):
        """A synthetic k10temp hwmon — the ALLY ladder's control sensor.
        Its default is the idle Tctl measured live on this box on
        2026-08-13 (32.6C at load average 0.35)."""
        node = tmp_path / "hwmon" / "hwmon4"
        node.mkdir(parents=True, exist_ok=True)
        (node / "name").write_text("k10temp\n")
        (node / "temp1_label").write_text("Tctl\n")
        (node / "temp1_input").write_text(f"{int(tctl * 1000)}\n")
        return node

    def add_ally():
        """A synthetic asus_custom_fan_curve hwmon, so the REAL apply_ally
        writes real files the tests can read back — the Ally surface is
        proved at its boundary, not by inspecting the ladder list."""
        node = tmp_path / "hwmon" / "hwmon0"
        node.mkdir(parents=True)
        (node / "name").write_text("asus_custom_fan_curve\n")
        for ch in (1, 2):
            (node / f"pwm{ch}_enable").write_text("2\n")
        return node

    return type("World", (), {"add_card": staticmethod(add_card),
                              "add_process": staticmethod(add_process),
                              "add_cpu": staticmethod(add_cpu),
                              "add_ally": staticmethod(add_ally)})


#: A benign reading for each surface's control channel, used for whichever
#: surface a test is not driving: cool, readable, and nowhere near any
#: threshold. Both are measured idle values from this box (2026-08-13).
_IDLE = {"edge_c": 32.0, "cpu_c": 33.0}

#: Sentinel so a test can say ``other_temp=None`` and mean "the OTHER
#: surface's sensor is unreadable" while the default means "held at a
#: cool idle" — two very different facts that None alone cannot tell
#: apart, and telling them apart is what the split is about.
_HELD_IDLE = object()


class Sim:
    """An injected clock and an injected temperature source, one tick at
    a time, driving ONE surface under test while the other is held idle
    and readable. Records every rung transition on each ladder as
    (t, from, to)."""

    def __init__(self, daemon, surface="dock", t0=0.0, dt=10.0,
                 profile=None):
        self.d = daemon
        self.key = surface
        self.surf = daemon.SURFACES[surface]
        self.other_key = next(k for k in daemon.SURFACE_KEYS if k != surface)
        self.t = t0
        self.dt = dt
        self.ctx = daemon.fresh_ctx(t0)
        # EVERY SCENARIO IN THIS FILE RUNS IN THE INFERENCE PROFILE unless
        # it says otherwise, and that is not an arbitrary default: the
        # inference profile IS the tuning this suite was written against
        # — all three pre-emption signals permitted (rise, load, engine
        # hint) and ladder_offset_c 0.0, i.e. the measured ladder
        # unshifted. So these tests go on asserting exactly the behaviour
        # they were written to pin, and the per-profile differences get
        # their own tests rather than silently editing these.
        self.profile = profile or daemon.PROFILE_INFERENCE
        self.ctx["profile"] = self.profile
        self.ctx["ascent"] = daemon.PROFILES[self.profile]["ascent"]
        self.transitions = []
        self.other_transitions = []

    # -- where this surface's ladder sits -------------------------------
    @property
    def st(self):
        return self.ctx["surfaces"][self.key]

    @property
    def other_st(self):
        return self.ctx["surfaces"][self.other_key]

    @property
    def rung(self):
        return self.st["rung"]

    @property
    def bottom(self):
        return self.surf["bottom"]

    def bar(self, rung):
        """This surface's entry threshold for ``rung``, in its own
        control temperature — the dock's are eGPU edge, the Ally's are
        CPU Tctl, and no test may hard-code either."""
        return self.surf["ladder_c"][rung]

    @property
    def rest(self):
        """A resting temperature for this surface: comfortably below its
        bottom rung's threshold, so nothing but the gates under test can
        hold the walk up."""
        return self.bar(self.bottom) - 9.0

    def tick(self, temp=None, *, junction=None, engines=(), power_w=None,
             busy_pct=None, other_temp=_HELD_IDLE, cpu_rpm=4600,
             gpu_rpm=4600, dock_pwm=180, ally_applied=True):
        """One main-loop tick: govern BOTH ladders on the facts, then the
        closed-loop readback (verify_tick) on the given readings — healthy
        by default (the measured low-rung values), so every scenario in
        this file exercises the same loop the daemon runs.

        ``temp`` is this surface's control temperature; the other
        surface's is held at a cool, readable idle unless a test sets
        ``other_temp`` (None means unreadable, which is what a test of
        the unreadable-sensor escalation wants). The eGPU load facts
        default to None — an unreadable signal, which is never load.
        dock_pwm=None means the dock is detached / its transaction
        failed; a reading of 0 means that fan surface reports stopped."""
        self.t += self.dt
        facts = {"engine_pids": list(engines), "junction_c": junction,
                 "power_w": power_w, "busy_pct": busy_pct}
        facts[self.surf["temp_key"]] = temp
        other = self.d.SURFACES[self.other_key]
        facts[other["temp_key"]] = (_IDLE[other["temp_key"]]
                                    if other_temp is _HELD_IDLE
                                    else other_temp)
        before = self.rung
        before_other = self.other_st["rung"]
        self.d.govern(self.ctx, facts, self.t)
        self.ctx["ally_ok"] = ally_applied
        self.ctx["dock_pwm"] = dock_pwm
        self.d.verify_tick(self.ctx,
                           {"cpu_fan_rpm": cpu_rpm, "gpu_fan_rpm": gpu_rpm,
                            "dock_pwm": dock_pwm},
                           self.t)
        if self.rung != before:
            self.transitions.append((self.t, before, self.rung))
        if self.other_st["rung"] != before_other:
            self.other_transitions.append(
                (self.t, before_other, self.other_st["rung"]))
        return self.rung

    def run(self, n, **kw):
        for _ in range(n):
            self.tick(**kw)

    def settle_to_bottom(self, temp=None):
        """Descend the honest way — through every gate — and fail loudly
        if it takes implausibly long."""
        temp = self.rest if temp is None else temp
        guard = 0
        while self.rung != self.bottom:
            self.tick(temp=temp)
            guard += 1
            assert guard < 200, "descent did not complete"


# ---------------------------------------------------------------------------
# descent — completes, and at the ladder's own pace
# ---------------------------------------------------------------------------
def test_a_full_descent_completes_with_the_ladders_count_and_spacing(
        daemon, surface):
    sim = Sim(daemon, surface)
    sim.run(60, temp=sim.rest)
    assert sim.rung == sim.bottom
    assert [(a, b) for _, a, b in sim.transitions] == \
        [(0, 1), (1, 2), (2, 3), (3, 4)], "one rung per step, no skips down"
    times = [t for t, _, _ in sim.transitions]
    assert times[0] == daemon.MIN_STEP_DWELL_S, \
        "the first step waits out a full dwell from boot"
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert gaps == [daemon.MIN_STEP_DWELL_S] * 3, \
        "steps are spaced by exactly the minimum dwell when nothing blocks"
    assert times[-1] <= 6 * 60, "a full descent completes in minutes"


def test_a_warm_surface_parks_at_the_rung_its_temperature_justifies(
        daemon, surface):
    """Warm enough for rung 2 but not rung 3: the ladder must stop
    exactly there and hold. Stated in each surface's own units — the
    dock's rung 2 wants edge <=49, the Ally's wants Tctl <=63."""
    sim = Sim(daemon, surface)
    temp = sim.bar(2) - daemon.STEP_HYSTERESIS_C
    assert temp > sim.bar(3), "the test needs a rung-2-but-not-3 reading"
    sim.run(120, temp=temp)
    assert sim.rung == 2
    assert len(sim.transitions) == 2


def test_a_slow_warming_surface_under_every_bar_is_made_to_wait(
        daemon, surface):
    """The stability clause, isolated: always below the threshold, never
    stable — a level test would step down; the trend test must not."""
    sim = Sim(daemon, surface)
    temp = sim.rest
    for _ in range(20):                    # +0.3C per tick
        sim.tick(temp=round(temp, 1))
        temp += 0.3
    rise_end = sim.t
    assert sim.transitions == [], "no step while the reading climbs"
    sim.run(12, temp=round(temp, 1))       # flatten out
    assert sim.transitions, "flat resumes the walk"
    assert sim.transitions[0][0] > rise_end, \
        "the first step waits for the climb to end"


# ---------------------------------------------------------------------------
# oscillation — the operator's stated worry, and the reason for the
# hysteresis + stability + backoff stack
# ---------------------------------------------------------------------------
def test_a_temperature_sitting_exactly_on_a_threshold_does_not_churn(
        daemon, surface):
    """Temperature parked at exactly the bottom rung's threshold for a
    simulated hour: too warm to enter the bottom rung (needs threshold
    minus hysteresis), not warm enough to be thrown out of the rung
    above. Three steps down, then stillness."""
    sim = Sim(daemon, surface)
    sim.run(360, temp=sim.bar(sim.bottom))
    assert sim.rung == sim.bottom - 1
    assert len(sim.transitions) == 3, \
        f"expected 3 settling steps then none, got {sim.transitions}"


def test_a_temperature_dithering_across_a_threshold_does_not_churn(
        daemon, surface):
    """+-0.7C around the bottom threshold at every tick, for an hour.
    Entry to the bottom rung needs the whole window at or below
    threshold-minus-2C, which the dither can never show, so the ladder
    settles one rung up and stays."""
    sim = Sim(daemon, surface)
    bottom_c = sim.bar(sim.bottom)
    for i in range(360):
        sim.tick(temp=bottom_c + (0.7 if i % 2 else -0.7))
    assert sim.rung == sim.bottom - 1
    assert len(sim.transitions) == 3


def test_dither_across_the_bottom_threshold_is_one_climb_then_stillness(
        daemon, surface):
    """The other side of the same coin: already AT the bottom when a
    +-0.7C dither around its ceiling starts. The first sample over the
    ceiling is a re-arm — correct — and it now costs the WHOLE ladder,
    because ascent is total by design. What matters is that it happens
    ONCE: the walk back down parks one rung short of the bottom
    (hysteresis keeps the dither out of re-entry), and two simulated
    hours produce no second climb. The price of the total-ascent policy
    under a dithering sensor is bounded, paid once, and paid in the cool
    direction."""
    sim = Sim(daemon, surface)
    sim.settle_to_bottom()
    settled = len(sim.transitions)
    bottom_c = sim.bar(sim.bottom)
    for i in range(720):
        sim.tick(temp=bottom_c + (0.7 if i % 2 else -0.7))
    after = sim.transitions[settled:]
    ups = [x for x in after if x[2] < x[1]]
    downs = [x for x in after if x[2] > x[1]]
    assert len(ups) == 1, f"one total climb, not a sawtooth: {after}"
    assert ups[0][2] == daemon.RUNG_TOP, "the one climb goes to the top"
    assert sim.rung == sim.bottom - 1, \
        "re-entry must not requalify from inside the dither"
    assert all(b - a == 1 for _, a, b in downs), \
        "the walk back down uses the rungs, one at a time"


# ---------------------------------------------------------------------------
# ascent — immediate, unconditional, and TOTAL: any rise goes to the top.
# The operator, verbatim: "we step up to 100% from there quickly - since
# load is going to be exponential - and use the intermediate rungs not as
# gating the climb but the descent."
# ---------------------------------------------------------------------------
def test_a_rise_mid_descent_goes_to_the_top_on_the_same_tick_no_dwell(
        daemon, surface):
    sim = Sim(daemon, surface)
    sim.run(13, temp=sim.rest)              # two steps down by t=130
    assert sim.rung == 2
    last_step = sim.st["last_step_at"]
    sim.tick(temp=sim.bar(2) + 1.0)         # above rung 2's own ceiling
    assert sim.rung == daemon.RUNG_TOP, \
        "any upward movement lands at the very top, same tick"
    assert sim.t - last_step < daemon.MIN_STEP_DWELL_S, \
        "the dwell gate must not apply to steps UP"


def test_a_rise_lands_at_the_top_not_at_the_rung_matching_the_reading(
        daemon, surface):
    """A reading that 'justifies' rung 1 (it is under rung 1's ceiling)
    picks no rung under a match-the-reading policy. That policy is gone:
    a surface that is warming is one whose NEXT reading is higher — cool
    first, let the gated descent find the right rung afterwards."""
    sim = Sim(daemon, surface)
    sim.settle_to_bottom()
    reading = sim.bar(1) - 3.0
    assert reading > sim.bar(2), "the reading must 'justify' rung 1"
    sim.tick(temp=reading)
    assert sim.rung == daemon.RUNG_TOP, "not rung 1: the very top"


def test_ascent_from_every_rung_lands_on_rung_0_in_one_tick(daemon, surface):
    for rung in range(1, daemon.SURFACES[surface]["rungs"]):
        sim = Sim(daemon, surface)
        sim.st["rung"] = rung
        sim.tick(temp=sim.bar(rung) + 0.5)
        assert sim.rung == daemon.RUNG_TOP, f"from rung {rung}"
        assert sim.ctx["pinned"] is False, "a re-arm is a step, not a pin"


def test_an_engine_appearing_is_a_preposition_hint_never_a_verdict(
        daemon, surface):
    """The fossil this replaces: comm == "llama-server" jumped the ladder
    straight to maximum. A NEW engine pid now pre-positions the ladder at
    PREPOSITION_RUNG so air is already moving when the load lands — and
    does nothing else. From at or above that rung nothing moves, it never
    pins, and it is EDGE-triggered: a resident engine is an appearance
    once, not a rolling justification, so descent resumes past the hint
    rung while the engine merely sits there.

    The hint is the ONE input both ladders share (an engine appearing is
    a guess about the machine, not evidence about a surface), so it is
    checked on both."""
    for rung in range(daemon.PREPOSITION_RUNG + 1,
                      daemon.SURFACES[surface]["rungs"]):
        sim = Sim(daemon, surface)
        sim.st["rung"] = rung
        sim.tick(temp=sim.rest, engines=[9001])
        assert sim.rung == daemon.PREPOSITION_RUNG, f"from rung {rung}"
        assert sim.ctx["pinned"] is False, "a hint never pins"
    for rung in range(0, daemon.PREPOSITION_RUNG + 1):
        sim = Sim(daemon, surface)
        sim.st["rung"] = rung
        sim.tick(temp=sim.rest, engines=[9001])
        assert sim.rung == rung, \
            f"at or above the hint rung ({rung}): a hint moves nothing"
    sim = Sim(daemon, surface)
    sim.st["rung"] = sim.bottom
    sim.tick(temp=sim.rest, engines=[7])     # appears: pre-position, once
    assert sim.rung == daemon.PREPOSITION_RUNG
    sim.run(30, temp=sim.rest, engines=[7])  # resident and idle thereafter
    assert sim.rung == sim.bottom, \
        "descent must walk past the hint rung while the engine only sits"


def test_an_unreadable_sensor_forces_the_top_and_holds_it(daemon, surface):
    sim = Sim(daemon, surface)
    sim.settle_to_bottom()
    sim.tick(temp=None)
    assert sim.rung == daemon.RUNG_TOP
    sim.run(60, temp=None)
    assert sim.rung == daemon.RUNG_TOP, "held while unreadable"
    assert sim.transitions[-1][2] == daemon.RUNG_TOP
    # and when the sensor returns, descent starts from a FRESH stability
    # window — the record was voided, not suspended
    sim.run(2, temp=sim.rest)
    assert sim.rung == daemon.RUNG_TOP, "two samples are not a window"
    sim.run(2, temp=sim.rest)
    assert sim.rung == 1, "a full fresh window resumes the walk"


def test_a_junction_excursion_forces_the_dock_top_not_one_rung(daemon):
    """Junction is an emergency ceiling and only ever an emergency
    ceiling — its response is the emergency response. It belongs to the
    DOCK: it is the eGPU's hotspot channel, and the Ally publishes no
    such thing (SURFACE_SIGNALS[ALLY]['ceiling'] is None)."""
    sim = Sim(daemon, daemon.DOCK)
    sim.settle_to_bottom()
    sim.tick(temp=sim.rest, junction=daemon.QUIET_JUNCTION_C + 1)
    assert sim.rung == daemon.RUNG_TOP
    assert sim.ctx["pinned"] is False


# ---------------------------------------------------------------------------
# load — maximum is forced by what the box is DOING, never by what a
# process is CALLED. The retired trigger (comm == "llama-server") was
# wrong in both directions on 2026-08-12, and both counter-examples from
# that day are pinned here. Since the split, each surface reads only its
# OWN load signals.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("surface,load,label", [
    ("dock", dict(power_w=160.0), "eGPU power 160W (measured: 165W)"),
    ("dock", dict(busy_pct=95), "eGPU 95% busy"),
    ("ally", dict(temp=95.0), "CPU Tctl 95.0C (the llama-bench peak)"),
])
def test_heavy_load_with_no_process_at_all_forces_maximum(daemon, surface,
                                                          load, label):
    """THE FALSE NEGATIVE — the dangerous one. 2026-08-12, this project's
    own session: a `cmake --build -j12` of llama.cpp, and a CPU inference
    benchmark run as `llama-bench --device none -ngl 0`, drove Tctl to
    95.0C — the hottest reading of the day — and NEITHER process is named
    llama-server. The old trigger was blind to both; the daemon had only
    absolute temperature to go on, reactively. Now: load is judged from
    what is OBSERVABLE — power, utilisation, temperature — with NO
    process in /proc at all, any single signal alone forces maximum on
    the same tick, and descent stays refused while it lasts."""
    sim = Sim(daemon, surface)
    sim.settle_to_bottom()
    kw = dict(load)
    kw.setdefault("temp", sim.rest)
    sim.tick(engines=[], **kw)
    assert sim.rung == daemon.RUNG_TOP, label
    assert sim.ctx["pinned"] is False
    sim.run(30, engines=[], **kw)
    assert sim.rung == daemon.RUNG_TOP, \
        f"{label}: descent must stay refused while the load lasts"


def test_a_resident_idle_engine_allows_the_bottom_rung(daemon, surface):
    """THE FALSE POSITIVE, fixed: a 14B resident at 10 W doing nothing
    used to hold every fan at 100% indefinitely. An engine present on
    every tick, at the measured resident-idle signals (10 W, 0% busy,
    idle Tctl), must not force maximum and must ALLOW the bottom rung:
    the ladder walks all the way down and rests there."""
    sim = Sim(daemon, surface)
    idle = dict(engines=[9001], power_w=10.0, busy_pct=0, temp=sim.rest)
    guard = 0
    while sim.rung != sim.bottom:
        sim.tick(**idle)
        guard += 1
        assert guard < 200, "a resident-but-idle engine held the fans up"
    sim.run(60, **idle)                      # ten more minutes, still idle
    assert sim.rung == sim.bottom, \
        "resident-but-idle must be able to REST at the bottom"


def test_rate_of_rise_triggers_ascent_before_any_absolute_threshold(
        daemon, surface):
    """The part that makes retiring the name check safe: the reason to
    watch a process at all was ANTICIPATION, and a fast rise anticipates
    better than an identity does. A +3C climb inside the trip window,
    with every sample below every rung threshold and every quiet bound,
    must already be at the top — heat is coming, and the fans go first.
    Each surface watches its OWN channel's slope."""
    sim = Sim(daemon, surface)
    sim.settle_to_bottom()
    lowest_bar = min(e for e in sim.surf["ladder_c"] if e is not None)
    climb = (sim.rest + 1.5, sim.rest + 3.0, sim.rest + 4.5)
    for reading in climb:
        assert reading < lowest_bar and reading < sim.surf["quiet_c"]
        sim.tick(temp=reading)
    assert sim.rung == daemon.RUNG_TOP, \
        f"{surface}: the slope is the evidence; no threshold was crossed"


def test_a_junction_jump_below_its_ceiling_never_rate_triggers(daemon):
    """Junction moves 30C in half a second at steady state (FINDINGS s4).
    It is an emergency CEILING and only ever that: a 20C junction jump
    under the ceiling must cause nothing at all."""
    sim = Sim(daemon, daemon.DOCK)
    sim.settle_to_bottom()
    settled = len(sim.transitions)
    for j in (30.0, 50.0, 34.0, 52.0):
        sim.tick(temp=sim.rest, junction=j)
    assert sim.transitions[settled:] == []


# ---------------------------------------------------------------------------
# backoff — a surface that keeps warming stops being asked
# ---------------------------------------------------------------------------
def test_a_thrown_back_bottom_costs_a_full_walk_and_does_not_escalate(
        daemon, surface, capsys):
    """What the old doubling test measured is gone BY DESIGN: a throw from
    the bottom now goes to the very top, and the walk back down is itself
    the spacing — the first down-step to survive its probation clears the
    backoff mid-walk, so five consecutive bottom excursions cost five
    IDENTICAL full walks (the doubled first dwell included), not an
    escalation to the cap. Between excursions the surface gets a complete
    top-of-ladder cooling pass, which is the operator's stated
    preference: err toward cool. Escalation survives for throws that
    interrupt the walk itself — the test below.

    The excursion is a SLOW drift out of the rung's ceiling (+2.5C in one
    tick, under the rise trip), which since the load rework is the only
    shape that reads as thrown-back: a FAST rise is load arriving and
    starts a fresh episode instead. Slow drift is exactly the sawtooth
    the backoff exists for — the chassis exhaust going away, not work."""
    sim = Sim(daemon, surface)
    warm = sim.bar(sim.bottom) - 2.0        # inside the rung, under its bar
    over = sim.bar(sim.bottom) + 0.5        # over the bar, under the trip
    assert over - warm < daemon.SURFACES[surface]["rise_trip_c"]
    sim.settle_to_bottom(temp=warm)
    waits = []
    for _ in range(5):
        sim.tick(temp=over)
        assert sim.rung == daemon.RUNG_TOP, "to the very top"
        thrown_at = sim.t
        guard = 0
        while sim.rung != sim.bottom:
            sim.tick(temp=warm)
            guard += 1
            assert guard < 200
        waits.append(sim.t - thrown_at)
    base = daemon.MIN_STEP_DWELL_S
    walk = base * daemon.BACKOFF_FACTOR + (sim.surf["rungs"] - 2) * base
    assert waits == [walk] * 5, \
        "five identical full walks — the ladder itself is the spacing now"
    out = capsys.readouterr().out
    assert "CAPPED" not in out, "the cap is never reached from the bottom"


def test_backoff_still_escalates_when_the_walk_keeps_being_thrown_back(
        daemon):
    """The cap's remaining role: a surface that keeps interrupting the
    DESCENT. A throw during a down-step's probation increments the
    backoff without an intervening clear, so each next attempt waits
    longer — the surface that keeps warming still stops being asked. The
    second throw is a junction excursion: a hotspot is a temperature
    throw, never a fresh-load episode."""
    sim = Sim(daemon, daemon.DOCK)
    warm, over = sim.bar(sim.bottom) - 2.0, sim.bar(sim.bottom) + 0.5
    sim.settle_to_bottom(temp=warm)
    sim.tick(temp=over)                      # throw 1: slow drift over the
    assert daemon.dwell_required_s(sim.st) == 2 * daemon.MIN_STEP_DWELL_S
    guard = 0
    while sim.rung == daemon.RUNG_TOP:       # wait out the doubled dwell
        sim.tick(temp=warm)
        guard += 1
        assert guard < 40
    sim.tick(temp=warm, junction=daemon.QUIET_JUNCTION_C + 1)   # throw 2,
    assert sim.rung == daemon.RUNG_TOP                          # in probation
    assert daemon.dwell_required_s(sim.st) == 4 * daemon.MIN_STEP_DWELL_S, \
        "a throw mid-walk escalates; only a step that HOLDS clears it"


def test_backoff_clears_after_a_step_that_holds(daemon, surface):
    sim = Sim(daemon, surface)
    warm, over = sim.bar(sim.bottom) - 2.0, sim.bar(sim.bottom) + 0.5
    sim.settle_to_bottom(temp=warm)
    sim.tick(temp=over)                     # k=1: a slow drift out
    assert daemon.dwell_required_s(sim.st) == 2 * daemon.MIN_STEP_DWELL_S
    sim.settle_to_bottom()                  # served the longer dwell
    sim.run(12, temp=sim.rest)              # survive probation at the rung
    assert daemon.dwell_required_s(sim.st) == daemon.MIN_STEP_DWELL_S, \
        "a step the surface accepted ends the episode"


# ---------------------------------------------------------------------------
# the closed loop — the daemon never trusts its own curve (FINDINGS s13).
# The same request value, 89, has been MEASURED applying 115 under one
# curve shape and 179-180 under another, and an all-zero low end applied 0
# with the fan STOPPED. So after applying, the daemon reads back — Ally
# tachometers, dock byte[9] — and a fan that is not obeying escalates ITS
# OWN ladder.
# ---------------------------------------------------------------------------
def test_a_stopped_ally_fan_escalates_only_after_the_required_streak(daemon):
    """0 rpm on a real tachometer, at a rung whose structural floor
    guarantees every fan turns. One and two bad samples must do NOTHING —
    a fan spinning up reads 0 briefly, and a single sample is not a
    condition — and the VERIFY_FAIL_TICKSth consecutive one must land at
    the very top on that same tick, no dwell."""
    for channel in ("cpu_rpm", "gpu_rpm"):
        sim = Sim(daemon, daemon.ALLY)
        sim.settle_to_bottom()
        settled = len(sim.transitions)
        for _ in range(daemon.VERIFY_FAIL_TICKS - 1):
            sim.tick(temp=sim.rest, **{channel: 0})
            assert sim.rung == sim.bottom, \
                f"{channel}: a streak short of the bar must not step"
            assert sim.st["verify_failed"] == ""
        sim.tick(temp=sim.rest, **{channel: 0})
        assert sim.rung == daemon.RUNG_TOP, \
            f"{channel}: the {daemon.VERIFY_FAIL_TICKS}th strike escalates"
        assert sim.st["verify_failed"]
        assert sim.transitions[settled:] == \
            [(sim.t, sim.bottom, daemon.RUNG_TOP)], \
            "straight to the top, one transition, same tick as the strike"


def test_one_bad_sample_is_forgiven_and_the_streak_resets(daemon):
    """Alternating dead/healthy readings for a simulated eternity: the
    streak resets on every healthy verifiable tick, so nothing ever
    escalates and nothing ever latches."""
    sim = Sim(daemon, daemon.ALLY)
    sim.settle_to_bottom()
    settled = len(sim.transitions)
    for _ in range(6):
        sim.tick(temp=sim.rest, cpu_rpm=0)
        sim.tick(temp=sim.rest)
    assert sim.rung == sim.bottom
    assert sim.transitions[settled:] == []
    assert sim.st["verify_failed"] == ""


def test_dock_applied_below_the_floor_escalates_identically(daemon, capsys):
    """The dock has no tachometer — byte[9] is the only signal that fan
    emits. Applied below its floor duty is either the measured stopped-fan
    shape (0 -> 0) or an unknown regime in the dangerous direction; both
    get the top rung. The bar is exact: applied == floor is obedience,
    one below is a strike. And the journal line must be unmistakable —
    this is not a normal transition."""
    sim = Sim(daemon, daemon.DOCK)
    floor = sim.surf["floor_duty"]
    sim.settle_to_bottom()
    sim.run(3, temp=sim.rest, dock_pwm=floor)         # boundary: healthy
    assert sim.rung == sim.bottom
    for _ in range(daemon.VERIFY_FAIL_TICKS - 1):
        sim.tick(temp=sim.rest, dock_pwm=floor - 1)
        assert sim.rung == sim.bottom
    sim.tick(temp=sim.rest, dock_pwm=floor - 1)
    assert sim.rung == daemon.RUNG_TOP
    out = capsys.readouterr().out
    assert "VERIFICATION FAILURE" in out, "loud and distinct, or it is noise"
    assert "s13" in out, "the journal line points at WHY this check exists"


def test_no_descent_while_the_verification_failure_persists(daemon, capsys):
    """The latch, isolated: cold surface, every thermal gate passing,
    dwell long since served — and the daemon still refuses every step down
    while the fan reads stopped, says so in the descent: field, and
    resumes through its own gates only once the readings recover."""
    sim = Sim(daemon, daemon.ALLY)
    sim.settle_to_bottom()
    sim.run(daemon.VERIFY_FAIL_TICKS, temp=sim.rest, cpu_rpm=0)
    assert sim.rung == daemon.RUNG_TOP
    sim.run(60, temp=sim.rest, cpu_rpm=0)   # ten cold minutes, fan still dead
    assert sim.rung == daemon.RUNG_TOP, \
        "no descent on ANY evidence while the fan is not obeying"
    facts = {"engine_pids": [], "cpu_c": sim.rest, "edge_c": 32.0,
             "junction_c": None}
    allowed, gate, why, _rem = daemon.descent_gate(sim.surf, sim.st, facts,
                                                   sim.t)
    assert allowed is False and gate == daemon.GATE_VERIFY
    assert "REFUSED" in why
    gate, phrase = daemon.descent_phrase(sim.ctx, sim.surf, sim.st, facts,
                                         sim.t)
    assert gate == daemon.GATE_VERIFY and "REFUSED" in phrase, \
        "the descent: field must say it plainly"
    sim.tick(temp=sim.rest)                 # the readings recover
    assert sim.st["verify_failed"] == ""
    assert "healthy again" in capsys.readouterr().out
    sim.settle_to_bottom()                  # descent resumes, gates and all


def test_an_unobservable_tick_holds_the_streak_rather_than_resetting(daemon):
    """No evidence is not good news. A detached dock (or a failed HID
    transaction) contributes nothing either way: it never escalates by
    itself — the eGPU leaves with the dock, and the unreadable-sensor
    escalation owns that case — but it must not LAUNDER a failing streak
    back to zero either."""
    sim = Sim(daemon, daemon.DOCK)
    sim.settle_to_bottom()
    settled = len(sim.transitions)
    sim.run(30, temp=sim.rest, dock_pwm=None)   # five detached minutes
    assert sim.rung == sim.bottom
    assert sim.transitions[settled:] == []
    sim.tick(temp=sim.rest, dock_pwm=0)         # strike 1
    sim.tick(temp=sim.rest, dock_pwm=None)      # unobservable: held
    sim.tick(temp=sim.rest, dock_pwm=0)         # strike 2
    assert sim.rung == sim.bottom
    sim.tick(temp=sim.rest, dock_pwm=0)         # strike 3
    assert sim.rung == daemon.RUNG_TOP


def test_a_dead_fan_at_the_top_latches_and_screams_without_stepping(
        daemon, capsys):
    """The worst case: the MAX curve is asserted and a fan still reads
    stopped. There is no rung above to escalate to — so the latch alone
    carries the response: hold the top, refuse all descent, and make the
    journal impossible to misread."""
    sim = Sim(daemon, daemon.ALLY)          # boot state IS the top
    sim.run(daemon.VERIFY_FAIL_TICKS, temp=sim.rest, gpu_rpm=0)
    assert sim.rung == daemon.RUNG_TOP
    assert sim.st["verify_failed"]
    assert "VERIFICATION FAILURE" in capsys.readouterr().out
    sim.run(60, temp=sim.rest, gpu_rpm=0)   # cold and dead: no descent, ever
    assert sim.rung == daemon.RUNG_TOP
    assert sim.transitions == []


# ---------------------------------------------------------------------------
# floors — no rung, and no payload, ever asks below the firmware's own;
# and no rung, on EITHER surface, can stop a fan (the operator's floor)
# ---------------------------------------------------------------------------
def _dock_payload_duties(daemon, monkeypatch, curve, floor=None):
    """Run ``curve`` through the REAL apply_dock and return the eight duty
    bytes that would reach the hardware — the dock surface proved at its
    boundary, not by inspecting the ladder list."""
    sent = []

    def fake_cmd(fd, payload):
        sent.append(list(payload))
        return bytes([0] * 9 + [111] + [0] * 290)

    monkeypatch.setattr(daemon, "find_dock", lambda: "/dev/hidrawX")
    monkeypatch.setattr(daemon, "dock_cmd", fake_cmd)
    state = {"fd": 42, "dev": "/dev/hidrawX", "floor": daemon.DOCK_DUTY_FLOOR}
    assert daemon.apply_dock(state, curve, floor) == 111
    set_curve = [p for p in sent if p[:2] == [0xD1, 0x01]]
    assert len(set_curve) == 1, "exactly one SetFanCurve per apply"
    return set_curve[0][2 + 8:2 + 16]       # 0xD1, 0x01, 8 temps, 8 duties


def _ally_written_duties(daemon, node, curve, floor=None):
    """Run ``curve`` through the REAL apply_ally against the synthetic
    hwmon and return the duties written, per channel."""
    assert daemon.apply_ally(curve, floor) is True
    return {ch: [int((node / f"pwm{ch}_auto_point{i}_pwm").read_text())
                 for i in range(1, 9)]
            for ch in (1, 2)}


def test_no_rung_asks_below_a_firmware_floor(daemon):
    for r, curve in enumerate(daemon.SURFACES[daemon.DOCK]["ladder"]):
        for (temp, duty), floor in zip(curve, daemon.DOCK_DUTY_FLOOR):
            assert duty >= floor, f"rung {r} point {temp}C: {duty} < {floor}"


def test_no_rung_on_either_surface_can_reach_zero(daemon, world, monkeypatch):
    """THE OPERATOR'S REQUIREMENT ("fan off is dangerous for prolonged use
    on a device that stays online 24x7"), proved structurally on BOTH
    LADDERS: every rung either ladder holds — today's five each and any
    rung a future edit adds — is pushed through its own REAL apply path,
    and no duty that would reach either fan surface is below that
    surface's floor. `dock pwm=0` and `cpu_fan=0rpm gpu_fan=0rpm`
    (observed 2026-08-12 — the defect this floor exists for) are
    unreachable by either ladder."""
    node = world.add_ally()
    for key in daemon.SURFACE_KEYS:
        surf = daemon.SURFACES[key]
        floor = surf["floor_duty"]
        assert floor > 0, f"{key}: a zero floor is no floor"
        for r, curve in enumerate(surf["ladder"]):
            dock = _dock_payload_duties(daemon, monkeypatch, curve, floor)
            assert min(dock) >= floor, f"dock payload, {key} rung {r}: {dock}"
            for ch, written in _ally_written_duties(daemon, node, curve,
                                                    floor).items():
                assert min(written) >= floor, \
                    f"ally pwm{ch}, {key} rung {r}: {written}"


def test_even_a_zeroed_curve_cannot_stop_a_fan(daemon, world, monkeypatch):
    """A constant somebody edits later must not be able to reach zero:
    hand both surfaces a curve of all zeros — a curve no rung should ever
    be, and the exact shape the old bottom rung asked at its low end — and
    the floor still holds at the hardware boundary."""
    zeroed = [(t, 0) for t, _ in daemon.MAX_CURVE]
    dock = _dock_payload_duties(daemon, monkeypatch, zeroed)
    assert min(dock) >= daemon.FLOOR_DUTY
    node = world.add_ally()
    for written in _ally_written_duties(daemon, node, zeroed).values():
        assert min(written) >= daemon.FLOOR_DUTY


def test_the_floor_is_the_operators_swept_choice_on_both_surfaces(daemon):
    """The floor curve is pinned to the OPERATOR'S CHOICE from the
    2026-08-13 three-point sweep (FINDINGS s15): low points 89/99, 70/80
    and 55/65 each held ~10 minutes, edge IDENTICAL (35-36C) at all
    three, zero verification failures — so the quietest was chosen:
    55/65, measured applying 131 (~51%) on the dock at 3900 Ally rpm.
    FLOOR_DUTY 45 is the CLAMP THAT PERMITS that choice (the old 89
    would have silently raised 55 back to 89 through never_stops), not
    itself the floor: it sits strictly BELOW every committed point.

    BOTH surfaces still ship that curve byte for byte — the split changed
    which signals walk each ladder, not what a rung asks for — which is
    what keeps the sweep's measurements applicable to both. Changing
    either is a hardware re-measurement, not an edit: bring a new
    measured run and update this test deliberately."""
    assert daemon.FLOOR_DUTY == 45
    assert daemon.QUIET_CURVE[:2] == [(30, 55), (40, 65)], \
        "the swept, chosen floor points"
    for key in daemon.SURFACE_KEYS:
        surf = daemon.SURFACES[key]
        assert surf["floor_duty"] == 45, key
        assert surf["ladder"][surf["bottom"]] == daemon.QUIET_CURVE, \
            f"{key}: the bottom rung must BE the measured floor curve"
        assert min(d for _, d in surf["quiet_curve"]) > surf["floor_duty"], \
            f"{key}: the clamp permits the floor curve; it never shapes it"


def test_the_bottom_rung_is_a_sustainable_resting_state(daemon, surface):
    """The old bottom rung stopped every fan, so the surface ALWAYS warmed
    out of it — resting there was a sawtooth by construction. With the
    floor holding measured applied duty, a flat surface stays put: an hour
    of flat readings at the bottom produces no step in either direction.
    Then a gentle drift up to the rung's own threshold — at the measured
    idle slope, well under the rise trip — and an hour parked exactly ON
    it: the rung is vacated only ABOVE its threshold, so the boundary
    itself is still rest."""
    sim = Sim(daemon, surface)
    bottom_c = sim.bar(sim.bottom)
    for start in (sim.rest, bottom_c - 2.0):
        sim = Sim(daemon, surface)
        sim.settle_to_bottom(temp=start)
        settled = len(sim.transitions)
        sim.run(360, temp=start)
        assert sim.rung == sim.bottom
        e = start
        while e < bottom_c:                 # +0.5C/tick = +1.5C per window,
            e = min(e + 0.5, bottom_c)      # half the +3C rise trip
            sim.tick(temp=round(e, 1))
        sim.run(360, temp=bottom_c)
        assert sim.rung == sim.bottom
        assert sim.transitions[settled:] == [], \
            "a surface at the bottom must rest there — no sawtooth"


def test_every_rung_is_monotonic_and_keeps_the_protective_tail(daemon):
    """The factory curve's failure was never starting slow — it was never
    finishing. Every rung of every ladder, the bottom included, must still
    reach 255 by 65C."""
    for key in daemon.SURFACE_KEYS:
        for r, curve in enumerate(daemon.SURFACES[key]["ladder"]):
            duties = [d for _, d in curve]
            assert duties == sorted(duties), f"{key} rung {r} not monotonic"
            assert curve[-1][1] == 255
            assert min(t for t, d in curve if d == 255) <= 65, f"{key} {r}"


def test_rung_zero_is_the_measured_max_curve_byte_for_byte(daemon):
    for key in daemon.SURFACE_KEYS:
        assert daemon.SURFACES[key]["ladder"][daemon.RUNG_TOP] == \
            daemon.MAX_CURVE, key


def test_the_ladder_is_geometric_in_duty_and_wide_in_temperature(daemon):
    """The re-spacing, pinned. DUTY: the idle-point request walks
    geometrically from the floor curve's idle — 178/133/99/74/55, steps
    45/34/25/19, FINER toward the floor — because ascent is total, so
    rungs are pure descent resolution and the resolution belongs where
    the surface settles. The walk's base is the BOTTOM CURVE's idle
    point, not FLOOR_DUTY: since the 2026-08-13 sweep (FINDINGS s15) the
    clamp (45) sits BELOW the curve it permits (idle ask 55). Both
    ladders carry the same duty walk — same curves, different signals.

    TEMPERATURE: each ladder is spaced in ITS OWN channel. The dock's
    thresholds are 5C apart across the eGPU's measured 35-58C working
    range; the Ally's are 10C apart across Tctl's much wider and much
    spikier one (idle 32.6C measured live 2026-08-13, 95.0C under CPU
    inference), and both leave a usable band wider than the hysteresis."""
    for key in daemon.SURFACE_KEYS:
        surf = daemon.SURFACES[key]
        idles = [curve[0][1] for curve in surf["ladder"]]
        assert idles == [178, 133, 99, 74, 55], key
        steps = [a - b for a, b in zip(idles, idles[1:])]
        assert steps == sorted(steps, reverse=True) and len(set(steps)) > 1, \
            f"{key}: steps must SHRINK toward the floor"
        bottom_idle = surf["quiet_curve"][0][1]
        ratio = surf["max_curve"][0][1] / bottom_idle
        for r, idle in enumerate(idles):
            expect = bottom_idle * ratio ** ((surf["bottom"] - r)
                                             / surf["bottom"])
            assert abs(idle - expect) <= 0.5, \
                f"{key} rung {r}: idle {idle} is off the geometric walk"
        gaps = [a - b for a, b in zip(surf["ladder_c"][1:],
                                      surf["ladder_c"][2:])]
        assert all(g > daemon.STEP_HYSTERESIS_C for g in gaps), \
            f"{key}: every rung needs a usable band wider than the hysteresis"

    dock = daemon.SURFACES[daemon.DOCK]
    assert dock["ladder_c"] == (None, 56.0, 51.0, 46.0, 41.0)
    assert dock["ladder_c"][dock["bottom"]] > 39.0, \
        "the dock's bottom threshold sits ABOVE the measured idle band"
    assert dock["ladder_c"][1] < 58.0, \
        "the dock's top threshold sits UNDER the workload guard's pause"

    ally = daemon.SURFACES[daemon.ALLY]
    assert ally["ladder_c"] == (None, 75.0, 65.0, 55.0, 45.0)
    assert ally["ladder_c"][ally["bottom"]] > 33.0, \
        "the Ally's bottom threshold sits above the measured idle Tctl"
    assert ally["ladder_c"][1] < daemon.CPU_LOAD_C, \
        "the whole Ally ladder lives under the heavy-work threshold"


def test_the_dock_payload_is_clamped_to_the_learned_floors(daemon,
                                                           monkeypatch):
    """Even a curve that asked below the floors (none does today) would
    leave this process already clamped — the duty logged must be a duty
    the hardware honours."""
    sent = []

    def fake_cmd(fd, payload):
        sent.append(list(payload))
        return bytes([0] * 9 + [123] + [0] * 290)

    monkeypatch.setattr(daemon, "find_dock", lambda: "/dev/hidrawX")
    monkeypatch.setattr(daemon, "dock_cmd", fake_cmd)
    state = {"fd": 42, "dev": "/dev/hidrawX", "floor": (50,) * 8}
    pwm = daemon.apply_dock(state, daemon.QUIET_CURVE)
    assert pwm == 123
    duties = sent[0][2 + 8:2 + 16]          # 0xD1, 0x01, 8 temps, 8 duties
    assert duties == [max(d, 50) for _, d in daemon.QUIET_CURVE]
    assert all(d >= 50 for d in duties)


def test_the_device_floor_read_confirms_merges_upward_or_falls_back(
        daemon, monkeypatch):
    def canned(reply):
        return lambda fd, payload: reply + bytes(300 - len(reply))

    # the reply FINDINGS s10 recorded — confirmed, used as-is
    monkeypatch.setattr(daemon, "dock_cmd", canned(
        bytes([0x5E, 0xD0, 0x04, 0, 0, 0, 0, 0x22, 0x36, 0x3E, 0x57])))
    st = {"fd": 7}
    daemon._dock_learn_floor(st)
    assert st["floor"] == daemon.DOCK_DUTY_FLOOR

    # a device claiming HIGHER floors wins, point-wise
    monkeypatch.setattr(daemon, "dock_cmd", canned(
        bytes([0x5E, 0xD0, 0x04, 0, 0, 0, 10, 40, 60, 70, 90])))
    st = {"fd": 7}
    daemon._dock_learn_floor(st)
    assert st["floor"] == (0, 0, 0, 10, 40, 60, 70, 90)

    # garbage (non-ascending) is a failed read, not a new fact
    monkeypatch.setattr(daemon, "dock_cmd", canned(
        bytes([0x5E, 0xD0, 0x04, 90, 0, 0, 0, 1, 2, 3, 4])))
    st = {"fd": 7}
    daemon._dock_learn_floor(st)
    assert st["floor"] == daemon.DOCK_DUTY_FLOOR


def test_apply_surfaces_sends_each_ladders_own_rung_to_its_own_hardware(
        daemon, world, monkeypatch):
    """The applied surface is half of what distinguishes the two ladders,
    so it is proved at the boundary: with the ladders at DIFFERENT rungs,
    the Ally hwmon must receive the Ally rung's curve and the dock's HID
    payload must carry the dock rung's — never one curve twice."""
    node = world.add_ally()
    sent = []

    def fake_cmd(fd, payload):
        sent.append(list(payload))
        return bytes([0] * 9 + [200] + [0] * 290)

    monkeypatch.setattr(daemon, "find_dock", lambda: "/dev/hidrawX")
    monkeypatch.setattr(daemon, "dock_cmd", fake_cmd)
    ctx = daemon.fresh_ctx(0.0)
    ctx["surfaces"][daemon.ALLY]["rung"] = 0
    ctx["surfaces"][daemon.DOCK]["rung"] = daemon.SURFACES[daemon.DOCK][
        "bottom"]
    daemon.apply_surfaces(ctx, {"fd": 42, "dev": "/dev/hidrawX",
                                "floor": daemon.DOCK_DUTY_FLOOR})
    assert ctx["ally_ok"] is True and ctx["dock_pwm"] == 200
    written = [int((node / f"pwm1_auto_point{i}_pwm").read_text())
               for i in range(1, 9)]
    assert written == [d for _, d in daemon.SURFACES[daemon.ALLY]["ladder"][0]]
    payload = [p for p in sent if p[:2] == [0xD1, 0x01]][0]
    dock_surf = daemon.SURFACES[daemon.DOCK]
    assert payload[2 + 8:2 + 16] == \
        [d for _, d in dock_surf["ladder"][dock_surf["bottom"]]]


# ---------------------------------------------------------------------------
# the socket contract around the ladders
# ---------------------------------------------------------------------------
def test_mode_max_pins_descent_off_on_both_ladders_until_mode_quiet(
        daemon, world, monkeypatch):
    """One verb, no target, both surfaces: an operator who asks this
    machine for maximum is asking for every fan it has."""
    world.add_card(edge=30.0, junction=30.0)
    world.add_cpu(tctl=33.0)
    sim = Sim(daemon)
    monkeypatch.setattr(daemon, "now", lambda: sim.t)
    assert daemon.handle("mode max", sim.ctx)["ok"] is True
    sim.run(120, temp=sim.rest)             # 20 idle-cool minutes
    for key in daemon.SURFACE_KEYS:
        assert sim.ctx["surfaces"][key]["rung"] == daemon.RUNG_TOP, \
            f"{key}: pinned means pinned"
    sim.ctx["interlock_ok_since"] = sim.t - daemon.QUIET_HOLD_S - 1
    reply = daemon.handle("mode quiet", sim.ctx)
    assert reply["ok"] is True and sim.ctx["pinned"] is False
    sim.settle_to_bottom()                  # descent resumed, gates and all


def test_neither_verb_accepts_a_parameter(daemon, world):
    """Neither mode verb accepts a decoration: any trailing token makes it
    an unknown verb, refused, with no state moved — a caller that
    misspells `quiet` must not be able to mistake silence for success.

    This constrains THESE TWO VERBS, not the vocabulary's size. A new
    state the daemon implements and can refuse on its own evidence gets
    its own compiled-in verb; that is not a parameter."""
    world.add_card(edge=30.0, junction=30.0)
    for attempt in ("mode max 3", "mode max --now", "mode quiet 2",
                    "mode quiet rung=4", "mode quiet 0x00",
                    "mode quiet dock", "mode max ally"):
        ctx = _fresh(daemon)
        reply = daemon.handle(attempt, ctx)
        assert reply["ok"] is False and "unknown verb" in reply["error"]
        assert ctx["pinned"] is False
        for key in daemon.SURFACE_KEYS:
            assert ctx["surfaces"][key]["rung"] == daemon.RUNG_TOP


def test_the_spinup_watchdog_releases_the_pin_and_descent_resumes(
        daemon, monkeypatch):
    sim = Sim(daemon)
    monkeypatch.setattr(daemon, "now", lambda: sim.t)
    daemon.handle("mode max", sim.ctx)
    assert sim.ctx["pinned"] and sim.ctx["watchdog_armed"]
    sim.t += daemon.SPINUP_WATCHDOG_S
    sim.ctx["interlock_ok_since"] = sim.t - daemon.QUIET_HOLD_S
    daemon.maybe_release_watchdog(sim.ctx, True, sim.t)
    assert sim.ctx["pinned"] is False and sim.ctx["watchdog_armed"] is False
    assert sim.rung == daemon.RUNG_TOP, \
        "the watchdog releases the pin; it never places the fans"
    sim.settle_to_bottom()


def test_status_reports_rung_blocking_gate_and_dwell_remaining_per_surface(
        daemon, world, monkeypatch):
    world.add_card(edge=32.0, junction=36.0)
    world.add_cpu(tctl=33.0)
    t0 = 1000.0
    monkeypatch.setattr(daemon, "now", lambda: t0)
    ctx = _fresh(daemon)
    for key in daemon.SURFACE_KEYS:
        st = ctx["surfaces"][key]
        temp = 32.0 if key == daemon.DOCK else 33.0
        st.update(rung=1, last_step_at=t0 - 10.0,
                  temp_history=[(t0 - 40 + i * 10, temp) for i in range(5)])
    got = daemon.status(ctx)
    for key in daemon.SURFACE_KEYS:
        s = got["surfaces"][key]
        assert s["rung"] == 1 and s["rung_count"] == 5
        assert s["mode"] == daemon.MODE_STEPPING
        assert s["descent_gate"] == daemon.GATE_DWELL
        assert "10s of 60s" in s["descent_blocked_by"]
        assert s["dwell_remaining_s"] == pytest.approx(50.0)
    assert got["mode"] == daemon.MODE_STEPPING
    assert got["pinned"] is False
    assert got["rung"] == 1, "the flat keys aggregate the loudest surface"


def test_status_names_the_pin_and_the_bottom(daemon, world):
    world.add_card(edge=32.0, junction=36.0)
    world.add_cpu(tctl=33.0)
    got = daemon.status(_fresh(daemon, pinned=True))
    assert got["descent_gate"] == "pinned"
    assert "mode quiet" in got["descent_blocked_by"]
    for key in daemon.SURFACE_KEYS:
        assert got["surfaces"][key]["descent_gate"] == "pinned"
    ctx = _fresh(daemon)
    for key in daemon.SURFACE_KEYS:
        ctx["surfaces"][key]["rung"] = daemon.SURFACES[key]["bottom"]
    got = daemon.status(ctx)
    assert got["descent_gate"] == "bottom"
    assert got["mode"] == daemon.MODE_QUIET


def test_the_machine_mode_is_the_loudest_surfaces(daemon, world):
    """`mode` is one word about a machine with two ladders, so it reports
    the LOUDEST true one: a reader who learns nothing else is never told
    a quieter story than the truth."""
    world.add_card(edge=32.0, junction=36.0)
    world.add_cpu(tctl=33.0)
    ctx = _fresh(daemon)
    for key in daemon.SURFACE_KEYS:
        ctx["surfaces"][key]["rung"] = daemon.SURFACES[key]["bottom"]
    assert daemon.mode_label(ctx) == daemon.MODE_QUIET
    ctx["surfaces"][daemon.ALLY]["rung"] = daemon.RUNG_TOP
    assert daemon.mode_label(ctx) == daemon.MODE_MAX, \
        "one surface at maximum makes the machine's word 'max'"
    ctx["surfaces"][daemon.ALLY]["rung"] = 2
    assert daemon.mode_label(ctx) == daemon.MODE_STEPPING
    got = daemon.status(ctx)
    assert got["surfaces"][daemon.ALLY]["mode"] == daemon.MODE_STEPPING
    assert got["surfaces"][daemon.DOCK]["mode"] == daemon.MODE_QUIET
    assert daemon.rung_summary(ctx) == "ally=rung2 dock=rung4"


def _fresh(daemon, **kw):
    """A ctx in the INFERENCE profile unless a test overrides it — the
    tuning this file was written against (see Sim.__init__). Pass
    profile=... to change it."""
    ctx = daemon.fresh_ctx(daemon.now() if not kw.get("_t") else kw["_t"])
    kw.pop("_t", None)
    ctx["profile"] = kw.pop("profile", daemon.PROFILE_INFERENCE)
    ctx["ascent"] = daemon.PROFILES[ctx["profile"]]["ascent"]
    ctx.update(kw)
    return ctx


# ---------------------------------------------------------------------------
# telemetry — the journal is the only instrument the operator has while
# this runs. It must report both ladders, stay ONE line, and stay
# greppable.
# ---------------------------------------------------------------------------
def test_the_tick_line_is_one_greppable_line_carrying_both_ladders(daemon):
    """The contract, pinned: `mode=` first (ten months of journal habit
    and every existing grep start there), then one field per ladder in
    the `ally=rung4 dock=rung0` shape, each with its own gate token and
    its own readings, then the quiet verdict. One line — a second line
    would double what an operator has to correlate at 3am — and not
    twice the length of the single-ladder line it replaces: the shared
    machinery is printed once at startup and never repeated here."""
    ctx = daemon.fresh_ctx(0.0)
    ctx.update(ally_ok=True, dock_pwm=131)
    ctx["surfaces"][daemon.ALLY]["rung"] = 0
    ctx["surfaces"][daemon.DOCK]["rung"] = 4
    facts = _facts()
    rpm = {"cpu_fan_rpm": 6500, "gpu_fan_rpm": 6500}
    line = daemon.tick_line(ctx, facts, rpm, "", 100.0, quiet_ok=True)

    assert "\n" not in line, "one line, or the operator correlates two"
    assert line.startswith("mode=max |"), "mode= stays first and greppable"
    assert line.endswith("quiet=yes"), "the quiet verdict is a token to grep"
    assert "ally=rung0/4" in line and "dock=rung4/4" in line
    assert "gate=" in line
    assert "6500/6500rpm" in line, "the Ally's readings, on the Ally's field"
    assert "pwm=131" in line, "the dock's reading, on the dock's field"
    assert line.index("ally=") < line.index("dock="), "stable field order"
    assert len(line) < 320, \
        f"the tick line is {len(line)} chars — it must not sprawl"
    # A resting machine is the common case and must not have got LONGER
    # for gaining a ladder: everything shared is in the startup banner.
    for key in daemon.SURFACE_KEYS:
        ctx["surfaces"][key]["rung"] = daemon.SURFACES[key]["bottom"]
    resting = daemon.tick_line(ctx, facts, rpm, "", 100.0, quiet_ok=True)
    assert len(resting) < 160, f"resting line is {len(resting)} chars"


def test_the_tick_line_names_a_detached_dock_and_a_failed_ally_apply(daemon):
    ctx = daemon.fresh_ctx(0.0)
    ctx.update(ally_ok=False, dock_pwm=None)
    line = daemon.tick_line(ctx, _facts(), {"cpu_fan_rpm": None,
                                            "gpu_fan_rpm": None},
                            "reason", 100.0)
    assert "dock=rung0/4 gate=" in line and "absent" in line
    assert "FAIL" in line, "an Ally curve that did not apply must be loud"


def test_the_startup_decoder_ring_prints_both_ladders(daemon):
    """"rung=2/4" in a 3am journal is a riddle unless the daemon said
    once, at startup, what each rung of each ladder means and which
    sensor drives it."""
    lines = daemon.banner_lines()
    assert sum(1 for line in lines if line.startswith("ladder[")) == 2
    joined = "\n".join(lines)
    assert "ladder[ally]" in joined and "ladder[dock]" in joined
    assert "driven by cpu Tctl" in joined and "driven by edge" in joined
    for key in daemon.SURFACE_KEYS:
        ring = next(x for x in lines if x.startswith(f"ladder[{key}]"))
        surf = daemon.SURFACES[key]
        for r, e in enumerate(surf["ladder_c"]):
            assert (f"rung{r}=max" if e is None else
                    f"rung{r}<={e:.0f}C") in ring, f"{key} rung {r}"
            assert f"idle {surf['ladder'][r][0][1]}" in ring
        assert "strikes -> max" in ring
        assert "\n" not in ring
    shared = next(x for x in lines if x.startswith("shared:"))
    assert "coupling:" in shared, "the one cross-surface rule is announced"


def test_status_reports_the_coupling_where_an_operator_will_look(daemon,
                                                                 world):
    """A live inference run is exactly when somebody asks "why are the
    Ally fans up?" — so the answer is in `status`, not only in the
    journal's scrollback."""
    world.add_card(edge=32.0, junction=33.0)
    world.add_cpu(tctl=33.0)
    ctx = daemon.fresh_ctx(0.0)
    got = daemon.status(ctx)
    assert got["coupled_held_s"] is None and got["coupled_floor_rung"] is None
    assert got["couple_hold_required_s"] == daemon.COUPLE_HOLD_S
    ctx["coupled_since"] = daemon.now() - daemon.COUPLE_HOLD_S - 1
    got = daemon.status(ctx)
    assert got["coupled_floor_rung"] == daemon.COUPLE_FLOOR_RUNG
    assert got["coupled_held_s"] >= daemon.COUPLE_HOLD_S
    assert got["surfaces"][daemon.ALLY]["floor_rung"] == \
        daemon.COUPLE_FLOOR_RUNG
    assert got["surfaces"][daemon.DOCK]["floor_rung"] is None, \
        "the coupling runs one way and the report says so"


# ---------------------------------------------------------------------------
# THE SPLIT. One surface's evidence moves one surface's fans.
#
# These are the tests the 2026-08-13 brief exists for. The failure they
# guard against is not a crash — it is the daemon being HELPFUL in the
# safe direction: escalating both surfaces on one surface's evidence,
# which is quiet, plausible, invisible in a journal, and exactly the
# behaviour that was removed.
# ---------------------------------------------------------------------------
def _facts(*, edge=32.0, cpu=33.0, junction=33.0, power_w=10.0, busy=0,
           engines=()):
    """A full facts dict at the measured idle of BOTH machines — eGPU
    edge 32C drawing 10 W at 0% busy (a resident model doing nothing),
    APU Tctl 33C (read live 2026-08-13) — so a test changes exactly one
    thing and the rest is a quiet machine."""
    return {"engine_pids": list(engines), "edge_c": edge, "cpu_c": cpu,
            "junction_c": junction, "power_w": power_w, "busy_pct": busy}


def _settled(daemon, t0=0.0):
    """Both ladders at their bottom rung, honestly walked there.

    IN THE INFERENCE PROFILE, like everything else in this file: these
    scenarios drive eGPU load and expect it to reach the top, which only
    a profile that permits load pre-emption does. See Sim.__init__.
    """
    ctx = daemon.fresh_ctx(t0)
    ctx["profile"] = daemon.PROFILE_INFERENCE
    ctx["ascent"] = daemon.PROFILES[daemon.PROFILE_INFERENCE]["ascent"]
    t = t0
    guard = 0
    while any(ctx["surfaces"][k]["rung"] != daemon.SURFACES[k]["bottom"]
              for k in daemon.SURFACE_KEYS):
        t += 10.0
        daemon.govern(ctx, _facts(), t)
        guard += 1
        assert guard < 200, "both ladders should settle"
    return ctx, t


def test_THE_MOTIVATING_CASE_a_cpu_spike_leaves_the_dock_alone(daemon,
                                                               capsys):
    """2026-08-13, observed: a `claude` CLI job — no inference engine
    anywhere, the eGPU idle at 10 W — drove Tctl +12.6C in 20s and the
    single ladder took EVERY fan to maximum:

        ladder: rung 4 -> 0 — cpu Tctl rising +12.6C in 20s
                              (trip: +3.0C per 30s)

    Raising the Ally fans was CORRECT and is asserted here. Raising the
    dock fan was not: it cools a physically separate card that was doing
    nothing. The dock must not move a rung — not to maximum, not to the
    middle, not at all — and its journal field must not mention the
    APU."""
    ctx, t = _settled(daemon)
    dock_bottom = daemon.SURFACES[daemon.DOCK]["bottom"]
    capsys.readouterr()

    for cpu in (33.0, 39.3, 45.6):           # +12.6C across two 10s ticks
        t += 10.0
        daemon.govern(ctx, _facts(cpu=cpu), t)

    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.RUNG_TOP, \
        "the Ally pair must go to maximum — the APU is what is heating"
    assert ctx["surfaces"][daemon.DOCK]["rung"] == dock_bottom, \
        "THE WHOLE POINT: the dock fan cools an idle card and must not move"

    out = capsys.readouterr().out
    assert "ladder[ally]: rung 4 -> 0" in out
    assert "cpu Tctl rising" in out
    assert "ladder[dock]" not in out, \
        "the dock ladder has nothing to say about a CPU spike"

    # and it STAYS put while the CPU stays hot: not a delayed coupling.
    for _ in range(30):
        t += 10.0
        daemon.govern(ctx, _facts(cpu=45.6), t)
    assert ctx["surfaces"][daemon.DOCK]["rung"] == dock_bottom


def test_THE_MIRROR_egpu_load_with_a_cool_apu_never_maxes_the_ally(daemon):
    """The other direction: a 165 W generating card with the APU at its
    measured idle. The dock goes to maximum on its own evidence; the Ally
    must NOT — its fans answer to Tctl. What the Ally does do is floor at
    the middle rung once the load is SUSTAINED (the eGPU-load coupling:
    the APU feeds that card), which is a floor and never an escalation."""
    ctx, t = _settled(daemon)
    ally_bottom = daemon.SURFACES[daemon.ALLY]["bottom"]

    t += 10.0
    daemon.govern(ctx, _facts(power_w=165.0, busy=100), t)
    assert ctx["surfaces"][daemon.DOCK]["rung"] == daemon.RUNG_TOP, \
        "the dock goes to maximum on the card's own signals"
    assert ctx["surfaces"][daemon.ALLY]["rung"] == ally_bottom, \
        "a cool APU does not get maximum because the card is busy"

    # sustained: the coupling floors the Ally at a middle rung, no more
    for _ in range(20):
        t += 10.0
        daemon.govern(ctx, _facts(power_w=165.0, busy=100), t)
    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.COUPLE_FLOOR_RUNG, \
        "sustained eGPU load raises the Ally FLOOR to the middle rung"
    assert ctx["surfaces"][daemon.ALLY]["rung"] != daemon.RUNG_TOP, \
        "a floor, never an escalation: the APU's own signals own maximum"


def test_an_unreadable_egpu_sensor_escalates_the_dock_only(daemon):
    """The dock is unplugged (or its PCI path moved) while the APU sits
    at its measured idle. The dock ladder holds maximum — an unreadable
    control sensor is never an assumption of cool — and the Ally ladder,
    whose own sensor reads fine, stays exactly where it was."""
    ctx, t = _settled(daemon)
    ally_bottom = daemon.SURFACES[daemon.ALLY]["bottom"]
    for _ in range(20):
        t += 10.0
        daemon.govern(ctx, _facts(edge=None, junction=None, power_w=None,
                                  busy=None), t)
    assert ctx["surfaces"][daemon.DOCK]["rung"] == daemon.RUNG_TOP
    assert ctx["surfaces"][daemon.ALLY]["rung"] == ally_bottom, \
        "a missing eGPU reading is no evidence at all about the APU"


def test_an_unreadable_tctl_escalates_the_ally_only(daemon, capsys):
    """The mirror, and the case that reverses a pre-split rule: a host
    with no k10temp (or a k10temp that stopped answering) loses the ALLY
    ladder's only control signal, so that ladder holds maximum — and the
    dock, reading its own card perfectly well, keeps governing."""
    ctx, t = _settled(daemon)
    dock_bottom = daemon.SURFACES[daemon.DOCK]["bottom"]
    capsys.readouterr()
    for _ in range(20):
        t += 10.0
        daemon.govern(ctx, _facts(cpu=None), t)
    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.RUNG_TOP
    assert ctx["surfaces"][daemon.DOCK]["rung"] == dock_bottom, \
        "a missing Tctl is no evidence at all about the eGPU"
    assert "the cpu Tctl sensor is UNREADABLE" in capsys.readouterr().out, \
        "the journal must name the sensor, or the loud host is a mystery"


def test_a_verification_failure_on_one_surface_does_not_move_the_other(
        daemon):
    """A stopped fan is evidence about THAT fan. The Ally tachometers and
    the dock's applied-PWM byte are different instruments on different
    controllers cooling different silicon, and neither says anything
    about the other — so the escalation, the latch and the descent
    refusal are all scoped to one ladder."""
    for failing, readings in (
            (daemon.ALLY, {"cpu_fan_rpm": 0, "gpu_fan_rpm": 0,
                           "dock_pwm": 180}),
            (daemon.DOCK, {"cpu_fan_rpm": 4600, "gpu_fan_rpm": 4600,
                           "dock_pwm": 0})):
        ctx, t = _settled(daemon)
        healthy = next(k for k in daemon.SURFACE_KEYS if k != failing)
        healthy_bottom = daemon.SURFACES[healthy]["bottom"]
        ctx.update(ally_ok=True, dock_pwm=readings["dock_pwm"])
        for _ in range(daemon.VERIFY_FAIL_TICKS):
            t += 10.0
            daemon.govern(ctx, _facts(), t)
            daemon.verify_tick(ctx, readings, t)
        assert ctx["surfaces"][failing]["rung"] == daemon.RUNG_TOP, failing
        assert ctx["surfaces"][failing]["verify_failed"], failing
        assert ctx["surfaces"][healthy]["rung"] == healthy_bottom, \
            f"{failing} failed; {healthy} must not have moved"
        assert ctx["surfaces"][healthy]["verify_failed"] == "", \
            f"{healthy} must not inherit {failing}'s latch"
        # and the healthy ladder is not GATED by somebody else's stopped
        # fan: it reports resting at its own bottom, not refused
        gate, phrase = daemon.descent_phrase(
            ctx, daemon.SURFACES[healthy], ctx["surfaces"][healthy],
            _facts(), t)
        assert gate == "bottom" and gate != daemon.GATE_VERIFY, phrase


# ---------------------------------------------------------------------------
# the coupling that is REAL and is kept: an engine loading the eGPU also
# heats the APU that feeds it. Expressed as a FLOOR on the Ally, never an
# escalation — see COUPLE_HOLD_S for what it is (and is not) built on.
# ---------------------------------------------------------------------------
def test_the_coupling_needs_the_load_to_be_sustained(daemon):
    """One tick of eGPU load must not raise the Ally's floor: a spike, a
    warm-up sample or a burst is not "sustained", and the whole licence
    for moving a fan on another surface's evidence is that the evidence
    lasted."""
    ctx, t = _settled(daemon)
    ally_bottom = daemon.SURFACES[daemon.ALLY]["bottom"]
    for _ in range(int(daemon.COUPLE_HOLD_S // 10)):
        t += 10.0
        daemon.govern(ctx, _facts(power_w=165.0, busy=100), t)
        assert ctx["surfaces"][daemon.ALLY]["rung"] == ally_bottom, \
            "the floor must not rise before the hold-down elapses"
    t += 10.0
    daemon.govern(ctx, _facts(power_w=165.0, busy=100), t)
    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.COUPLE_FLOOR_RUNG


def test_the_coupling_is_released_when_the_load_stops(daemon):
    """It is a floor while the load lasts, not a latch that outlives it:
    the load stops, the floor goes, and the Ally walks back down through
    its own gates — the same shape as every other revocation here."""
    ctx, t = _settled(daemon)
    for _ in range(20):
        t += 10.0
        daemon.govern(ctx, _facts(power_w=165.0, busy=100), t)
    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.COUPLE_FLOOR_RUNG
    assert daemon.coupled_floor(ctx, t) == daemon.COUPLE_FLOOR_RUNG
    guard = 0
    while ctx["surfaces"][daemon.ALLY]["rung"] != \
            daemon.SURFACES[daemon.ALLY]["bottom"]:
        t += 10.0
        daemon.govern(ctx, _facts(), t)      # the model finished
        guard += 1
        assert guard < 200, "the Ally never came back down"
    assert daemon.coupled_floor(ctx, t) is None


def test_the_coupled_floor_blocks_descent_and_says_so_by_name(daemon):
    """The refusal must not borrow a thermal gate's name. An operator
    asking "why are the Ally fans up?" gets the real answer — the card's
    load, not the APU's temperature — in the gate token and in the
    field."""
    ctx, t = _settled(daemon)
    for _ in range(20):
        t += 10.0
        daemon.govern(ctx, _facts(power_w=165.0, busy=100), t)
    surf, st = daemon.SURFACES[daemon.ALLY], ctx["surfaces"][daemon.ALLY]
    floor = daemon.coupled_floor(ctx, t)
    allowed, gate, why, _rem = daemon.descent_gate(surf, st, _facts(), t,
                                                    floor)
    assert allowed is False and gate == daemon.GATE_COUPLED
    assert "the APU feeds that card" in why
    gate, phrase = daemon.descent_phrase(ctx, surf, st, _facts(), t, floor)
    assert gate == daemon.GATE_COUPLED and "dock" in phrase


def test_the_ally_signals_still_own_maximum_while_the_coupling_holds(daemon):
    """The floor is the most the coupling may do. If the APU actually
    heats — which is what the coupling anticipates — the Ally's OWN
    evidence takes it to the top, on the same tick, exactly as it would
    with no card attached."""
    ctx, t = _settled(daemon)
    for _ in range(20):
        t += 10.0
        daemon.govern(ctx, _facts(power_w=165.0, busy=100), t)
    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.COUPLE_FLOOR_RUNG
    t += 10.0
    daemon.govern(ctx, _facts(cpu=daemon.CPU_LOAD_C + 1, power_w=165.0,
                              busy=100), t)
    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.RUNG_TOP, \
        "a hot APU is the Ally's own evidence and outranks any floor"


def test_the_coupling_runs_in_one_direction_only(daemon):
    """There is no reverse coupling, and adding one would be the brief's
    own defect: a hot APU says nothing about a card sitting at 10 W in
    its own enclosure with its own fan. The Ally at maximum for a
    simulated hour must leave the dock resting at its floor."""
    ctx, t = _settled(daemon)
    dock_bottom = daemon.SURFACES[daemon.DOCK]["bottom"]
    for _ in range(360):
        t += 10.0
        daemon.govern(ctx, _facts(cpu=daemon.CPU_LOAD_C + 5), t)
    assert ctx["surfaces"][daemon.ALLY]["rung"] == daemon.RUNG_TOP
    assert ctx["surfaces"][daemon.DOCK]["rung"] == dock_bottom
    assert ctx["coupled_since"] is None


# ---------------------------------------------------------------------------
# THE REGRESSION. The reason the ladder exists at all.
# ---------------------------------------------------------------------------
def test_regression_2026_08_10_the_ten_hour_pin_is_now_a_short_excursion(
        daemon):
    """Replay of the observed incident, on the governor's own clock:

        03:31:04  quiet GRANTED — held 53s
        03:37:37  re-arming: edge 46.0C above the 45C quiet threshold
        03:40:08 .. 13:41:04  mode=max, ten hours, interlock passing on
                  every tick, nothing ever stepping back down

    The re-arm was CORRECT and is asserted here (the excursion vacates
    the bottom rung on its first tick). The DEFECT was everything after:
    descent existed only as a socket verb. Now the card returns to 32C
    and the daemon must walk back down BY ITSELF — the ten hours become
    minutes, bounded by dwell-plus-backoff, not by whoever next sends a
    verb. (A granted `mode quiet` today means exactly "descent enabled",
    which is also the boot state, so reaching the bottom through the
    governor IS the granted-quiet state the journal shows at 03:35.)

    It was a DOCK event — an eGPU edge reading — and since 2026-08-13 it
    is replayed on the dock ladder alone."""
    sim = Sim(daemon, daemon.DOCK)
    sim.settle_to_bottom(temp=33.0)          # 03:35 quiet, dock near-silent
    assert sim.rung == sim.bottom

    sim.tick(temp=46.0)                      # 03:37:37, the exact number
    assert sim.rung == daemon.RUNG_TOP, \
        "re-arming was CORRECT — and total: ascent goes to the top"
    assert sim.ctx["pinned"] is False, "a re-arm is a step, not a sentence"
    thrown_at = sim.t

    guard = 0
    while sim.rung != sim.bottom:            # the card is back at 32C
        sim.tick(temp=32.0)
        guard += 1
        assert guard < 400, "the daemon pinned instead of walking back down"
    excursion = sim.t - thrown_at
    assert excursion <= 6 * 60, (
        f"the excursion cost {excursion:.0f}s; the incident's answer was "
        f"36000s and the fix must be minutes")
