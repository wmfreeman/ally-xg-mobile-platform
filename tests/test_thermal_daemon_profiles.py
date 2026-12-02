"""The four performance profiles — and above all, what none of them can do.

A profile changes how EAGER this daemon is: whether load, a rate of rise
or an engine appearing may force the fans to maximum before a
temperature has confirmed anything. The tests that matter most here are
therefore the NEGATIVE ones: that no profile can lower the floor, lower
rung 0, move the junction ceiling, or stop the daemon answering a card
that is genuinely too hot.

Self-contained on purpose. These are the safety pins for the profile
feature, so they build their own facts and drive govern_surface directly
rather than borrowing the ladder suite's harness — a safety test should
not be able to break because another file's fixtures moved.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_DAEMON = _ROOT / "thermal" / "bin" / "system-thermal-daemon.py"

#: Spelled out rather than read from the module, so a profile silently
#: renamed or dropped fails here instead of quietly reducing coverage.
PROFILE_NAMES = ("passive", "balanced", "aggressive", "inference")

#: FINDINGS s17: the measured peak on this card with the fans working,
#: during a real 14B run. The guard's pause threshold must sit ABOVE it,
#: or it throttles healthy work — which is the defect being fixed.
HEALTHY_PEAK_EDGE_C = 68.0
HEALTHY_PEAK_JUNCTION_C = 83.0

#: The card's own declared limit, read from its hwmon (temp1_crit ==
#: temp2_crit). This is the SW CTF that powers the HOST off.
CARD_CRIT_C = 100.0


def _load():
    spec = importlib.util.spec_from_file_location(
        "system_thermal_daemon_profiles", _DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def daemon():
    return _load()


@pytest.fixture(params=PROFILE_NAMES)
def profile(request):
    """Every profile. The parameterisation IS the assertion that the
    guarantees below are properties of the daemon, not of a tuning."""
    return request.param


@pytest.fixture(params=["ally", "dock"])
def surface(request):
    return request.param


def facts(*, edge=33.0, junction=35.0, power_w=10.0, busy=0, cpu=35.0,
          engines=()):
    """One tick's facts, cool and idle by default."""
    return {"engine_pids": list(engines), "edge_c": edge,
            "junction_c": junction, "power_w": power_w,
            "busy_pct": busy, "cpu_c": cpu}


def in_profile(daemon, name):
    """A ctx with ``name`` actually INSTALLED — the real apply path, so
    SURFACES carries that profile's ladder, not just its label."""
    ctx = daemon.fresh_ctx(0.0)
    assert daemon.apply_profile(ctx, name) == [], f"{name} refused"
    return ctx


def at_bottom(daemon, ctx, key):
    """Park a surface on its bottom rung and return (surf, state)."""
    surf = daemon.SURFACES[key]
    st = ctx["surfaces"][key]
    st["rung"] = surf["bottom"]
    return surf, st


def rest_c(surf):
    """Comfortably below the bottom rung's own threshold."""
    return surf["ladder_c"][surf["bottom"]] - 9.0


def set_temp(key, f, value):
    f["cpu_c" if key == "ally" else "edge_c"] = value
    return f


# ---------------------------------------------------------------------------
# the table itself
# ---------------------------------------------------------------------------
def test_the_four_profiles_are_exactly_these_four(daemon):
    assert tuple(daemon.PROFILE_KEYS) == PROFILE_NAMES
    assert set(daemon.PROFILES) == set(PROFILE_NAMES)


def test_every_profile_builds_a_legal_ladder_on_both_surfaces(daemon, profile):
    """install_config() re-proves the structural floor on every candidate.
    A profile that could not survive that is not shippable."""
    v = daemon.profile_values(profile)
    assert daemon.config_problems(v) == [], f"{profile} fails validation"
    ctx = daemon.fresh_ctx(0.0)
    assert daemon.apply_profile(ctx, profile) == []


def test_aggressive_and_inference_are_the_measured_ladder_unshifted(daemon):
    """The measured thresholds must remain reachable with no offset, or
    the 2026-08-13 sweep stops describing anything that runs."""
    for name in ("aggressive", "inference"):
        assert daemon.PROFILES[name]["ladder_offset_c"] == 0.0
    ctx = in_profile(daemon, "aggressive")
    assert tuple(daemon.SURFACES["dock"]["ladder_c"]) == \
        tuple(daemon._DEFAULTS["dock"]["LADDER_C"])
    assert tuple(daemon.SURFACES["ally"]["ladder_c"]) == \
        tuple(daemon._DEFAULTS["ally"]["LADDER_C"])


def test_the_offsets_are_ordered_passive_quietest(daemon):
    """A higher offset lets the ladder rest lower to a higher
    temperature, so passive must offset the most and never less than
    balanced."""
    off = {n: daemon.PROFILES[n]["ladder_offset_c"] for n in PROFILE_NAMES}
    assert off["passive"] > off["balanced"] > off["aggressive"] == 0.0
    assert off["inference"] == 0.0


def test_switching_profiles_twice_does_not_compound_the_offset(daemon):
    """profile_values() derives from CONFIG_BASE every time. If it ever
    derived from what is installed, two switches would shift twice and
    the ladder would drift upward until it stopped cooling anything."""
    ctx = daemon.fresh_ctx(0.0)
    base = tuple(daemon.SURFACES["dock"]["ladder_c"])
    daemon.apply_profile(ctx, "passive")
    once = tuple(daemon.SURFACES["dock"]["ladder_c"])
    daemon.apply_profile(ctx, "passive")
    assert tuple(daemon.SURFACES["dock"]["ladder_c"]) == once
    daemon.apply_profile(ctx, "balanced")
    daemon.apply_profile(ctx, "passive")
    assert tuple(daemon.SURFACES["dock"]["ladder_c"]) == once
    daemon.apply_profile(ctx, "aggressive")
    assert tuple(daemon.SURFACES["dock"]["ladder_c"]) == base


# ---------------------------------------------------------------------------
# WHAT NO PROFILE MAY DO. The point of the feature.
# ---------------------------------------------------------------------------
def test_rung_zero_is_the_max_curve_in_every_profile(daemon, profile,
                                                     surface):
    """THE GUARANTEE: "passive" must never mean "cannot be cooled". If a
    profile could lower the top, a thermal excursion in that profile
    would have less than the full fan range to answer with."""
    in_profile(daemon, profile)
    surf = daemon.SURFACES[surface]
    assert surf["ladder"][daemon.RUNG_TOP] == list(surf["max_curve"])
    assert surf["ladder"][daemon.RUNG_TOP] == list(daemon.MAX_CURVE)


def test_no_profile_can_lower_the_floor(daemon, profile, surface):
    in_profile(daemon, profile)
    surf = daemon.SURFACES[surface]
    assert surf["floor_duty"] == daemon.FLOOR_DUTY > 0
    for rung, curve in enumerate(surf["ladder"]):
        for _temp, duty in curve:
            assert duty >= surf["floor_duty"], f"rung {rung} below the floor"


def test_no_profile_can_move_the_junction_ceiling(daemon, profile):
    """The dock's emergency ceiling is the eGPU's over-temperature
    switch. It is identical in all four profiles."""
    in_profile(daemon, profile)
    assert daemon.SURFACES["dock"]["ceiling"][1] == daemon.QUIET_JUNCTION_C


def test_an_unreadable_sensor_forces_the_top_in_every_profile(
        daemon, profile, surface):
    """An unreadable control sensor is not pre-emption, so no profile's
    ascent set is consulted for it."""
    ctx = in_profile(daemon, profile)
    surf, st = at_bottom(daemon, ctx, surface)
    f = set_temp(surface, facts(), None)
    daemon.govern_surface(ctx, surf, st, f, 10.0)
    assert st["rung"] == daemon.RUNG_TOP, \
        f"{profile}/{surface}: an unreadable sensor must force maximum"


def test_a_junction_excursion_forces_the_dock_top_in_every_profile(
        daemon, profile):
    """The hotspot gate. 30 C in half a second (s4) is why it exists and
    why no profile gets to decline it."""
    ctx = in_profile(daemon, profile)
    surf, st = at_bottom(daemon, ctx, "dock")
    over = daemon.SURFACES["dock"]["ceiling"][1] + 5.0
    f = facts(edge=rest_c(surf), junction=over)
    daemon.govern_surface(ctx, surf, st, f, 10.0)
    assert st["rung"] == daemon.RUNG_TOP, \
        f"{profile}: a junction excursion must force maximum"


def test_a_temperature_above_the_current_rung_forces_the_top_in_every_profile(
        daemon, profile, surface):
    """The rung's own bar. This is the gate that makes passive SAFE: it
    answers temperature even though it anticipates nothing."""
    ctx = in_profile(daemon, profile)
    surf, st = at_bottom(daemon, ctx, surface)
    over = surf["ladder_c"][surf["bottom"]] + 1.0
    f = set_temp(surface, facts(), over)
    daemon.govern_surface(ctx, surf, st, f, 10.0)
    assert st["rung"] == daemon.RUNG_TOP, \
        f"{profile}/{surface}: {over}C above the rung bar must force maximum"


# ---------------------------------------------------------------------------
# WHAT A PROFILE DOES CHANGE: pre-emption.
# ---------------------------------------------------------------------------
def test_load_pre_emption_follows_the_profile(daemon, profile):
    """Significant load forces the top in aggressive and inference, and
    is declined by passive and balanced.

    DOCK ONLY, and for a real reason: the Ally's load signal IS its
    control temperature (cpu Tctl), so any Tctl high enough to be load
    is also above the rung's bar and would force the top through the
    safety gate in every profile. The dock's power and utilisation
    signals are independent of its edge temperature, so the dock is the
    only surface where load can be isolated from heat.
    """
    ctx = in_profile(daemon, profile)
    surf, st = at_bottom(daemon, ctx, "dock")
    f = facts(edge=rest_c(surf), junction=40.0, power_w=200.0, busy=99)
    daemon.govern_surface(ctx, surf, st, f, 10.0)
    expects_top = daemon.ASCENT_LOAD in daemon.PROFILES[profile]["ascent"]
    if expects_top:
        assert st["rung"] == daemon.RUNG_TOP, \
            f"{profile} permits load pre-emption and did not take it"
    else:
        assert st["rung"] == surf["bottom"], \
            f"{profile} declines load pre-emption but moved anyway"


def test_rate_of_rise_pre_emption_follows_the_profile(daemon, profile):
    """A fast rise that stays BELOW the rung's bar: only the rate trigger
    can see it, so this isolates the rise gate from the bar gate."""
    ctx = in_profile(daemon, profile)
    surf, st = at_bottom(daemon, ctx, "dock")
    base = rest_c(surf)
    daemon.govern_surface(ctx, surf, st, facts(edge=base, junction=40.0), 10.0)
    assert st["rung"] == surf["bottom"], "the first cool tick must not move"
    climbed = base + daemon.RISE_TRIP_C + 2.0
    assert climbed < surf["ladder_c"][surf["bottom"]], \
        "the probe must stay under the bar or it proves nothing"
    daemon.govern_surface(ctx, surf, st,
                          facts(edge=climbed, junction=40.0), 20.0)
    expects_top = daemon.ASCENT_RISE in daemon.PROFILES[profile]["ascent"]
    if expects_top:
        assert st["rung"] == daemon.RUNG_TOP, \
            f"{profile} permits rise pre-emption and did not take it"
    else:
        assert st["rung"] == surf["bottom"], \
            f"{profile} declines rise pre-emption but moved anyway"


def test_only_inference_takes_the_engine_hint(daemon, profile, surface):
    """An engine appearing is a guess about the future, so it belongs to
    the one profile that exists for engines."""
    ctx = in_profile(daemon, profile)
    surf, st = at_bottom(daemon, ctx, surface)
    f = set_temp(surface, facts(engines=[9001]), rest_c(surf))
    daemon.govern_surface(ctx, surf, st, f, 10.0)
    if profile == "inference":
        assert st["rung"] == daemon.PREPOSITION_RUNG, \
            "inference pre-positions on a new engine pid"
    else:
        assert st["rung"] == surf["bottom"], \
            f"{profile} must ignore the engine hint"


def test_the_hint_bookkeeping_runs_even_where_the_hint_is_declined(daemon):
    """Switching INTO inference must not fire the hint for an engine that
    was already resident: ctx['hint_pids'] has to track reality in every
    profile, not only where the hint is permitted."""
    ctx = in_profile(daemon, "passive")
    surf, st = at_bottom(daemon, ctx, "dock")
    f = facts(edge=rest_c(surf), junction=40.0, engines=[4242])
    daemon.govern_surface(ctx, surf, st, f, 10.0)
    daemon.govern_surface(ctx, daemon.SURFACES["ally"],
                          ctx["surfaces"]["ally"], f, 10.0)
    assert 4242 in ctx["hint_pids"], "a declined hint must still be recorded"
    assert daemon.apply_profile(ctx, "inference") == []
    st["rung"] = surf["bottom"]
    daemon.govern_surface(ctx, daemon.SURFACES["dock"], st, f, 20.0)
    assert st["rung"] == surf["bottom"], \
        "an engine resident before the switch is not a fresh appearance"


# ---------------------------------------------------------------------------
# the guard, and its recalibration
# ---------------------------------------------------------------------------
def test_only_the_inference_profile_arms_the_guard(daemon, profile):
    armed = daemon.PROFILES[profile]["guard"] is not None
    assert armed == (profile == "inference")


def test_the_guard_thresholds_sit_above_healthy_and_below_crit(daemon):
    """THE RECALIBRATION, pinned.

    The old pause threshold was 58 C edge, BELOW this card's measured
    healthy peak of 68 C with the fans working — which is why it paused
    on 11 of 12 scored turns of a real run. FINDINGS s17 named the
    calibration as the defect and deferred the fix to a section that was
    never written. These are that fix.
    """
    g = daemon.GUARD_INFERENCE
    assert g["pause_edge_c"] > HEALTHY_PEAK_EDGE_C, \
        "a pause threshold below the healthy peak throttles healthy work"
    assert g["resume_edge_c"] > HEALTHY_PEAK_EDGE_C, \
        "resuming below the healthy peak guarantees an immediate re-pause"
    assert g["pause_edge_c"] <= CARD_CRIT_C - 15.0, \
        "the pause must leave real headroom under the SW CTF"
    assert g["resume_edge_c"] < g["pause_edge_c"]
    assert g["pause_edge_c"] - g["resume_edge_c"] >= 5.0, "need hysteresis"
    assert g["pause_edge_c"] != 58.0, "the regression being prevented"


def test_the_guard_only_fires_once_the_fans_are_already_maxed(daemon):
    """Coherence with the daemon. DOCK_LADDER_C's top entry threshold is
    the edge at which the dock fan goes to maximum; the guard must sit
    well above it, so pausing the workload is an escalation after air has
    failed rather than a substitute for moving it."""
    dock_top_bar = daemon.DOCK_LADDER_C[1]
    assert daemon.GUARD_INFERENCE["pause_edge_c"] > dock_top_bar + 15.0


def test_the_guard_ceiling_stays_under_the_cards_own_limit(daemon):
    g = daemon.GUARD_INFERENCE
    assert HEALTHY_PEAK_JUNCTION_C < g["ceiling_junction_c"] < CARD_CRIT_C


def test_status_reports_the_levers_it_READ_not_only_the_ones_it_ASKED_FOR(
        daemon, monkeypatch):
    """The fans are never trusted from the request - the dock's curve is
    read back every tick. The power levers had no such check, so a write
    that silently failed would have been reported as applied forever.
    That is the same fiction s19 caught in the slot park."""
    ctx = in_profile(daemon, "inference")   # wants performance / mode 5
    monkeypatch.setattr(daemon, "read_power_levers",
                        lambda: ("performance", 5))
    got = daemon.profile_status(ctx)
    assert got["platform_profile"] == "performance"      # intended
    assert got["platform_profile_actual"] == "performance"
    assert got["pp_power_profile_mode_actual"] == 5
    assert got["power_levers_agree"] is True


def test_a_lever_the_hardware_did_not_take_is_reported_as_disagreement(
        daemon, monkeypatch):
    ctx = in_profile(daemon, "inference")
    monkeypatch.setattr(daemon, "read_power_levers", lambda: ("quiet", 2))
    got = daemon.profile_status(ctx)
    assert got["platform_profile"] == "performance"      # what we asked
    assert got["platform_profile_actual"] == "quiet"     # what it has
    assert got["power_levers_agree"] is False


def test_a_detached_dock_is_not_a_disagreement(daemon, monkeypatch):
    """A None eGPU mode means there is no card to hold one - which is a
    missing card, not a failed write."""
    ctx = in_profile(daemon, "inference")
    monkeypatch.setattr(daemon, "read_power_levers",
                        lambda: ("performance", None))
    assert daemon.profile_status(ctx)["power_levers_agree"] is True


def test_apply_power_records_the_outcome_not_the_intent(daemon, monkeypatch):
    """A failed lever must be re-logged when it recovers, so the recorded
    state has to carry whether each write actually worked."""
    ctx = in_profile(daemon, "aggressive")
    monkeypatch.setattr(daemon, "write", lambda path, val: False)
    daemon.apply_power(ctx)
    failed = ctx["power_applied"]
    assert failed is not None and failed[1] is False and failed[2] is False
    monkeypatch.setattr(daemon, "write", lambda path, val: True)
    daemon.apply_power(ctx)
    assert ctx["power_applied"] != failed, \
        "recovery must change the recorded state, or it is never re-logged"
    assert ctx["power_applied"][1] is True


def test_read_power_levers_ignores_the_per_clock_subrows(daemon, tmp_path,
                                                         monkeypatch):
    """pp_power_profile_mode interleaves the profile rows with per-clock
    sub-rows that also start with a digit. Only the profile row carries
    the '*' in its NAME field."""
    pci = tmp_path / "0000:03:00.0"
    pci.mkdir()
    (pci / "pp_power_profile_mode").write_text(
        "PROFILE_INDEX(NAME) CLOCK_TYPE(NAME) FPS\n"
        " 0 BOOTUP_DEFAULT :\n"
        "                    0(       GFXCLK)       0       5\n"
        " 5        COMPUTE*:\n"
        "                    0(       GFXCLK)       0       5\n")
    monkeypatch.setattr(daemon, "PCI_ROOT", str(tmp_path))
    monkeypatch.setattr(daemon, "EGPU_PCI", "0000:03:00.0")
    assert daemon.read_power_levers()[1] == 5


def test_status_publishes_the_guard_thresholds_as_the_single_source(daemon):
    """thermal-guard.sh reads its calibration from here. If status stopped
    publishing it, the guard would need its own copy — which is exactly
    the drift this repo just finished removing."""
    ctx = in_profile(daemon, "inference")
    got = daemon.profile_status(ctx)
    assert got["profile"] == "inference"
    assert got["guard_armed"] is True
    assert got["guard"] == daemon.GUARD_INFERENCE
    cool = in_profile(daemon, "passive")
    assert daemon.profile_status(cool)["guard"] is None
    assert daemon.profile_status(cool)["guard_armed"] is False


# ---------------------------------------------------------------------------
# the socket vocabulary and persistence
# ---------------------------------------------------------------------------
def test_the_profile_verbs_are_a_closed_enum(daemon):
    """Four exact strings. A decorated profile verb is an unknown verb,
    not a parameter that needs validating."""
    assert set(daemon.PROFILE_VERBS) == {f"profile {n}" for n in PROFILE_NAMES}
    ctx = in_profile(daemon, "aggressive")
    for bad in ("profile passive 3", "profile", "profile PASSIVE",
                "profile passive --now", "profile turbo", "profile dock"):
        reply = daemon.handle(bad, ctx)
        assert reply["ok"] is False and "unknown verb" in reply["error"], bad
        assert ctx["profile"] == "aggressive", f"{bad} moved the profile"


def test_every_profile_verb_is_accepted_and_reported(daemon, profile):
    ctx = in_profile(daemon, "aggressive")
    reply = daemon.handle(f"profile {profile}", ctx)
    assert reply["ok"] is True
    assert reply["profile"] == profile
    assert ctx["profile"] == profile
    assert daemon.handle("status", ctx)["profile"] == profile


def test_the_unknown_verb_reply_lists_the_profile_verbs(daemon):
    ctx = in_profile(daemon, "aggressive")
    verbs = daemon.handle("nonsense", ctx)["verbs"]
    for name in PROFILE_NAMES:
        assert f"profile {name}" in verbs


def test_a_saved_profile_round_trips(daemon, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(daemon, "PROFILE_STATE",
                        str(tmp_path / "state" / "profile"))
    assert daemon.save_profile("passive") is True
    assert daemon.load_saved_profile()[0] == "passive"


def test_an_unknown_saved_profile_falls_back_and_says_so(daemon, tmp_path,
                                                         monkeypatch):
    state = tmp_path / "profile"
    state.write_text("turbo\n")
    monkeypatch.setattr(daemon, "PROFILE_STATE", str(state))
    name, why = daemon.load_saved_profile()
    assert name == daemon.DEFAULT_PROFILE
    assert "turbo" in why


def test_a_missing_saved_profile_runs_the_default(daemon, tmp_path,
                                                  monkeypatch):
    monkeypatch.setattr(daemon, "PROFILE_STATE", str(tmp_path / "absent"))
    name, why = daemon.load_saved_profile()
    assert name == daemon.DEFAULT_PROFILE == "balanced"
    assert "no saved profile" in why


def test_the_default_profile_still_answers_temperature(daemon):
    """Whatever the default is, it must carry the safety switch — which
    it does by construction, since the switch is in no ascent set. This
    pins the weaker claim that the default is a REAL profile and that
    booting into it leaves the full fan range available."""
    assert daemon.DEFAULT_PROFILE in daemon.PROFILE_KEYS
    ctx = in_profile(daemon, daemon.DEFAULT_PROFILE)
    for key in daemon.SURFACE_KEYS:
        assert ctx["surfaces"][key]["rung"] == daemon.RUNG_TOP, \
            "every surface boots at full cooling regardless of profile"
        surf = daemon.SURFACES[key]
        assert surf["ladder"][daemon.RUNG_TOP] == list(daemon.MAX_CURVE)
