#!/usr/bin/env python3
"""Render `ally-platform status`: the daemon's JSON on stdin, sysfs for the rest.

A FILE, NOT AN INLINE STRING. This started life embedded in ally-platform
as `python3 -c '...'` and broke three times on quoting: a single quote
anywhere in the Python closes the shell's own single-quoted string, and a
backslash inside an f-string expression is a syntax error. Rendering is
too long to live inside another language's quoting rules.

READ-ONLY. It opens nothing it can write and takes no arguments.
"""

from __future__ import annotations

import glob
import json
import os
import sys

B, R, D, RED, YEL = "\033[1m", "\033[0m", "\033[2m", "\033[31m", "\033[33m"

EGPU = os.environ.get("EGPU_PCI", "0000:03:00.0")
IGPU = os.environ.get("IGPU_PCI", "0000:09:00.0")
PCI = "/sys/bus/pci/devices"
CPUFREQ = "/sys/devices/system/cpu"


def rd(path, cast=str, default=None):
    try:
        with open(path) as fh:
            return cast(fh.read().strip())
    except Exception:
        return default


def hwmon(pci):
    found = glob.glob(f"{PCI}/{pci}/hwmon/hwmon*")
    return found[0] if found else None


def dpm_current(pci, table):
    """The level marked '*' in a pp_dpm_* table, as its label."""
    try:
        with open(f"{PCI}/{pci}/{table}") as fh:
            for line in fh:
                if line.strip().endswith("*"):
                    return line.split(":", 1)[1].replace("*", "").strip()
    except Exception:
        pass
    return None


def section(title):
    print()
    print(f"{B}{title}{R}")


def main():
    try:
        d = json.load(sys.stdin)
    except Exception as exc:
        print(f"could not read the daemon's reply: {exc}", file=sys.stderr)
        return 1
    if not d.get("ok"):
        print(f"daemon refused: {d.get('error')}", file=sys.stderr)
        return 1

    h = hwmon(EGPU)

    # ---------------------------------------------------------- profile --
    prof = d.get("profile")
    if prof:
        print(f"{B}PROFILE{R}  {prof}  {D}{d.get('profile_blurb', '')}{R}")
        print(f"         pre-empts on: "
              f"{d.get('profile_ascent_summary', '?')}")
        apu_want = d.get("platform_profile", "?")
        apu_got = d.get("platform_profile_actual")
        mode_want = d.get("pp_power_profile_mode")
        mode_got = d.get("pp_power_profile_mode_actual")
        agree = d.get("power_levers_agree")
        print(f"         APU platform_profile={apu_want}"
              f"   eGPU {d.get('pp_power_profile_name', '?')}")
        if agree is False:
            # The hardware does not hold what the profile asked for. Say
            # so loudly: reporting the request as though it were the state
            # is the fiction this column exists to prevent.
            print(f"         {YEL}LEVERS DISAGREE{R} - hardware has"
                  f" platform_profile={apu_got}, pp mode={mode_got}")
        elif agree is None:
            print(f"         {D}(this daemon does not read the levers"
                  f" back){R}")
        guard = d.get("guard")
        if guard:
            print(f"         guard ARMED - pause edge "
                  f"{guard['pause_edge_c']:.0f}C, resume "
                  f"{guard['resume_edge_c']:.0f}C")
        else:
            print(f"         guard not armed "
                  f"{D}(the inference profile arms it){R}")
    else:
        print(f"{B}PROFILE{R}  {YEL}not reported{R} "
              f"{D}- this daemon predates profiles{R}")

    # ----------------------------------------------------- temperatures --
    section("TEMPERATURES")
    if h:
        for ch in (1, 2, 3):
            label = rd(f"{h}/temp{ch}_label")
            val = rd(f"{h}/temp{ch}_input", int)
            crit = rd(f"{h}/temp{ch}_crit", int)
            if label and val is not None:
                tail = f"  {D}(crit {crit // 1000}C){R}" if crit else ""
                print(f"  eGPU {label:<10} {val / 1000:>6.1f} C{tail}")
    else:
        print(f"  eGPU            {D}no hwmon - dock detached or parked{R}")
    cpu = d.get("cpu_c")
    if cpu is not None:
        print(f"  CPU  Tctl       {cpu:>6.1f} C")
    else:
        print("  CPU  Tctl          n/a")

    # ------------------------------------------------------------- fans --
    section("FANS")
    for key, label in (("ally", "Ally"), ("dock", "dock")):
        surf = (d.get("surfaces") or {}).get(key)
        if surf:
            print(f"  {label:<5} rung {surf['rung']}/{surf['rung_count'] - 1}"
                  f"   {D}{surf['descent_blocked_by']}{R}")
    print(f"  cpu_fan {d.get('cpu_fan_rpm', '?')} rpm"
          f"   gpu_fan {d.get('gpu_fan_rpm', '?')} rpm"
          f"   dock pwm {d.get('dock_applied_pwm', '?')}/255")
    failed = d.get("verify_failed")
    if failed:
        print(f"  {RED}verify: {failed}{R}")

    # ------------------------------------------------------------ power --
    section("POWER")
    watts = d.get("power_w")
    if watts is not None:
        print(f"  eGPU draw       {watts:>6.1f} W")
    else:
        print("  eGPU draw          n/a")
    if h:
        cap = rd(f"{h}/power1_cap", int)
        cmin = rd(f"{h}/power1_cap_min", int)
        cmax = rd(f"{h}/power1_cap_max", int)
        if cap:
            fixed = ""
            if cmin is not None and cmin == cmax:
                fixed = f"  {D}(fixed - no adjustable range){R}"
            print(f"  eGPU cap        {cap / 1_000_000:>6.0f} W{fixed}")
    policy = rd("/sys/devices/platform/asus-nb-wmi/throttle_thermal_policy",
                str, "-")
    apu = d.get("platform_profile") or rd(
        "/sys/firmware/acpi/platform_profile", str, "?")
    print(f"  APU profile     {apu:>6}"
          f"   {D}throttle_thermal_policy={policy}{R}")

    # ----------------------------------------------------------- clocks --
    section("CLOCKS")
    cur = [rd(p, int) for p in
           sorted(glob.glob(f"{CPUFREQ}/cpu*/cpufreq/scaling_cur_freq"))]
    cur = [v for v in cur if v]
    if cur:
        gov = rd(f"{CPUFREQ}/cpu0/cpufreq/scaling_governor", str, "?")
        mx = rd(f"{CPUFREQ}/cpu0/cpufreq/cpuinfo_max_freq", int)
        top = f"{mx // 1000}" if mx else "?"
        print(f"  CPU    {min(cur) // 1000:>5}-{max(cur) // 1000} MHz"
              f"   {D}avg {sum(cur) // len(cur) // 1000},"
              f" {len(cur)} cores, max {top}, governor {gov}{R}")
    else:
        print("  CPU                n/a")
    if h:
        for ch, name in ((1, "core"), (2, "memory")):
            label = rd(f"{h}/freq{ch}_label", str, "")
            val = rd(f"{h}/freq{ch}_input", int)
            if val is not None:
                idle = f"  {D}(idle - clock gated){R}" if val == 0 else ""
                print(f"  eGPU   {name:<6} {val // 1_000_000:>5} MHz"
                      f"   {D}[{label}]{R}{idle}")
        sclk = dpm_current(EGPU, "pp_dpm_sclk")
        mclk = dpm_current(EGPU, "pp_dpm_mclk")
        if sclk or mclk:
            print(f"         {D}dpm level: sclk {sclk or '?'},"
                  f" mclk {mclk or '?'}{R}")
        total = rd(f"{PCI}/{EGPU}/mem_info_vram_total", int)
        used = rd(f"{PCI}/{EGPU}/mem_info_vram_used", int)
        if total:
            print(f"  eGPU   VRAM  {used // (1024 ** 2):>5} /"
                  f" {total // (1024 ** 2)} MiB"
                  f"   {D}{d.get('busy_pct', '?')}% busy{R}")
    igpu = dpm_current(IGPU, "pp_dpm_sclk")
    if igpu:
        print(f"  iGPU   core  {igpu:>9}   {D}[Radeon 780M]{R}")

    # ------------------------------------------------------------- dock --
    section("DOCK")
    attached = "attached" if d.get("dock_attached") else "DETACHED"
    print(f"  eGPU            {attached}")
    if d.get("pinned"):
        print(f"  {YEL}pinned at maximum by an operator request"
              f" (mode max){R}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
