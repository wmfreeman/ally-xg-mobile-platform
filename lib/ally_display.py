#!/usr/bin/env python3
"""Poll the display connectors, split by which GPU owns them.

READ-ONLY and compositor-independent: this is the KERNEL's own view, from
/sys/class/drm, so it is accurate on a headless box where xrandr and
friends have nothing to talk to. Arranging displays is a separate problem
and a separate backend - see ally-platform's display_backend().

Writeback connectors are skipped: they are virtual sinks, not outputs.
"""

from __future__ import annotations

import glob
import os
import sys

B, R, D = "\033[1m", "\033[0m", "\033[2m"
EGPU = os.environ.get("EGPU_PCI", "0000:03:00.0")
DRM = "/sys/class/drm"


def rd(path, default=""):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except Exception:
        return default


def owner(card):
    try:
        return os.path.basename(os.path.realpath(f"{DRM}/{card}/device"))
    except Exception:
        return "?"


def main():
    cards = {}
    for path in sorted(glob.glob(f"{DRM}/card*/device")):
        card = path.split("/")[-2]
        if "-" not in card:
            cards[card] = owner(card)

    rows = []
    for path in sorted(glob.glob(f"{DRM}/card*-*/status")):
        conn = path.split("/")[-2]
        card, _, name = conn.partition("-")
        if name.startswith("Writeback"):
            continue
        modes = [m for m in rd(f"{DRM}/{conn}/modes").splitlines() if m]
        rows.append({
            "pci": cards.get(card, "?"),
            "name": name,
            "status": rd(path),
            "enabled": rd(f"{DRM}/{conn}/enabled") or "?",
            "modes": modes,
        })

    for on_dock, title in ((True, "XG Mobile dock outputs"),
                           (False, "Ally internal outputs")):
        sel = [r for r in rows if (r["pci"] == EGPU) == on_dock]
        if not sel:
            continue
        print(f"  {title}:")
        for r in sel:
            mark = "*" if r["status"] == "connected" else " "
            tail = ""
            if r["status"] == "connected" and r["modes"]:
                tail = f"  best {r['modes'][0]}"
            print(f"   {mark} {r['name']:<12} {r['status']:<13}"
                  f" enabled={r['enabled']}{tail}")
        print()

    live = [r for r in rows if r["status"] == "connected"]
    dock = [r for r in live if r["pci"] == EGPU]
    print(f"  {len(live)} connected display(s); {len(dock)} on the dock")
    if not dock:
        print(f"  {D}nothing attached to the dock's DP-1 / HDMI-A-1{R}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
