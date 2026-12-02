#!/usr/bin/env python3
"""List the display connectors: who owns them, their state, and whether
anything is really there.

READ-ONLY and compositor-independent. This is the KERNEL's own view, from
/sys/class/drm, so it is accurate on a headless box where xrandr and
friends have nothing to talk to.

FORCED AND REAL READ THE SAME. Writing on/off to a connector's `status`
sets the DRM force state, and a later read returns the FORCED value with
no flag to say so - there is no sysfs attribute that distinguishes them.
EDID disambiguates it, which is why the byte count is a column:

    status        edid      means
    ------------  --------  ----------------------------------------
    connected     present   a real display, detected normally
    connected     absent    FORCED on - nothing is actually plugged in
    disconnected  absent    nothing there (or forced off with nothing there)
    disconnected  present   FORCED off while a display IS attached

Writeback connectors are skipped: they are virtual sinks, not outputs.

  ally_display.py            the table
  ally_display.py --plain    index|connector|card|owner|status|enabled|edid
                             for the shell to act on
"""

from __future__ import annotations

import glob
import os
import sys

B, R, D, YEL, GRN = "\033[1m", "\033[0m", "\033[2m", "\033[33m", "\033[32m"
EGPU = os.environ.get("EGPU_PCI", "0000:03:00.0")
DRM = "/sys/class/drm"


def rd(path, default=""):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except Exception:
        return default


def edid_bytes(conn):
    """How many bytes of EDID the connector actually yields.

    READ IT, do not stat it: sysfs reports size 0 (or 4096) for these
    files whatever their contents, so os.path.getsize() returns 0 for a
    connector with a perfectly good EDID - which previously made a real
    display look FORCED.
    """
    try:
        with open(f"{DRM}/{conn}/edid", "rb") as fh:
            return len(fh.read())
    except Exception:
        return 0


def console_card():
    """The card whose framebuffer the TTY console is on, or ''.

    Turning that card's only output off blanks the console, so the caller
    needs to know which one it is.
    """
    for fb in sorted(glob.glob("/sys/class/graphics/fb[0-9]*")):
        try:
            pci = os.path.basename(os.path.realpath(f"{fb}/device"))
        except Exception:
            continue
        for path in glob.glob(f"{DRM}/card[0-9]*/device"):
            card = path.split("/")[-2]
            if "-" in card:
                continue
            if os.path.basename(os.path.realpath(path)) == pci:
                return card
    return ""


def collect():
    cards = {}
    for path in sorted(glob.glob(f"{DRM}/card*/device")):
        card = path.split("/")[-2]
        if "-" not in card:
            cards[card] = os.path.basename(os.path.realpath(path))

    rows = []
    for path in sorted(glob.glob(f"{DRM}/card*-*/status")):
        conn = path.split("/")[-2]
        card, _, name = conn.partition("-")
        if name.startswith("Writeback"):
            continue
        pci = cards.get(card, "?")
        rows.append({
            "conn": conn,
            "card": card,
            "name": name,
            "pci": pci,
            "owner": "XG Mobile dock" if pci == EGPU else "Ally internal",
            "status": rd(path),
            "enabled": rd(f"{DRM}/{conn}/enabled") or "?",
            "edid": edid_bytes(conn),
            "modes": [m for m in rd(f"{DRM}/{conn}/modes").splitlines() if m],
        })
    # dock outputs first: they are the ones this platform is about
    rows.sort(key=lambda r: (r["pci"] != EGPU, r["name"]))
    for i, r in enumerate(rows, 1):
        r["index"] = i
    return rows


def verdict(row):
    """What the status/EDID pair actually means."""
    if row["status"] == "connected":
        return "real" if row["edid"] else "FORCED on"
    if row["status"] == "disconnected" and row["edid"]:
        return "FORCED off"
    return ""


def main():
    rows = collect()
    plain = "--plain" in sys.argv[1:]

    if plain:
        for r in rows:
            print(f"{r['index']}|{r['conn']}|{r['card']}|{r['owner']}"
                  f"|{r['status']}|{r['enabled']}|{r['edid']}")
        return 0

    con = console_card()
    print(f"   {'#':<3} {'connector':<12} {'owner':<16} {'status':<13}"
          f" {'enabled':<9} {'EDID':<8} note")
    for r in rows:
        note = verdict(r)
        if r["card"] == con and r["enabled"] == "enabled":
            note = (note + "  " if note else "") + "console"
        colour = ""
        if r["status"] == "connected":
            colour = YEL if not r["edid"] else GRN
        elif note.startswith("FORCED"):
            colour = YEL
        mark = "*" if r["status"] == "connected" else " "
        edid = f"{r['edid']}B" if r["edid"] else "-"
        best = r["modes"][0] if r["modes"] else ""
        tail = note or (f"{D}{best}{R}" if best else "")
        reset = R if colour else ""      # no stray reset when uncoloured
        print(f" {mark} {r['index']:<3} {colour}{r['name']:<12}{reset}"
              f" {r['owner']:<16} {r['status']:<13} {r['enabled']:<9}"
              f" {edid:<8} {tail}")

    live = [r for r in rows if r["status"] == "connected"]
    dock = [r for r in live if r["pci"] == EGPU]
    real = [r for r in live if r["edid"]]
    print()
    print(f"  {len(live)} connector(s) report connected"
          f" ({len(real)} with EDID, {len(dock)} on the dock)")
    if not dock:
        print(f"  {D}nothing attached to the dock's outputs{R}")
    if con:
        print(f"  {D}TTY console is on {con}'s framebuffer{R}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
