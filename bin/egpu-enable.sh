#!/usr/bin/env bash
# Open the XG Mobile PCIe gate, then wait for the link to train.
#
# THE THING EVERYONE MISSES. On this platform the dock being physically
# connected is NOT the same as the card being on the bus. asus-nb-wmi
# exposes two separate attributes:
#
#   egpu_connected   read-only  1 = the dock is physically attached
#   egpu_enable      writable   1 = the PCIe interface is actually ENABLED
#
# egpu_enable does NOT persist across a reboot. Observed on this host:
#
#   19:57:49  pciehp: Slot(0): Card present   <- dock attached at boot
#   19:57:49  pciehp: Slot(0): No link        <- but the gate was closed
#   20:00:36  pciehp: Slot(0): Link Up        <- after egpu_enable=1
#   20:00:36  pci 0000:03:00.0: [1002:73df]   <- card enumerates
#
# So after every boot the dock can be plugged in, powered, its fan HID
# visible, and `egpu_connected` reading 1, while lspci shows nothing at all.
#
# THIS IS ALSO WHY A BUS RESCAN IS USELESS HERE. `echo 1 > /sys/bus/pci/rescan`
# re-runs enumeration over links that are already up; it cannot train a link
# the firmware is holding down. The gate is the lever, not the rescan.
#
# THERE ARE TWO LEVERS, NOT ONE. The firmware gate above decides whether the
# interface may come up at all; the HOTPLUG SLOT decides whether the physical
# interface is powered:
#
#   /sys/bus/pci/slots/<slot>/power      1 = up, 0 = down
#
# Activation asserts the gate and then the slot, in that order. Deactivation
# reverses it: the slot is parked FIRST, so the devices are unconfigured while
# the gate is still open, and only then is the gate closed. Closing the gate
# on a still-enumerated card is what leaves a stale device behind.
#
# NEVER HARDCODE THE SLOT NAME. The slot DIRECTORY name is assigned by
# whichever hotplug driver claimed the port — pciehp names it by slot number
# ("0"), acpiphp by address ("0000:01:00") — so the name is the volatile part
# and the ADDRESS is the identity. This is the same lesson as never hardcoding
# a GPU index, pointing the other way, and slot_dir() below resolves it: by
# the card's own sysfs path when the card is present, and by the root port's
# secondary bus number when it is not (which is exactly when enabling needs
# it).
#
# PARKING THE SLOT TAKES THE eGPU's SENSORS WITH IT. The thermal daemon's
# interlock is built on them, so it will correctly read an unreadable sensor
# and hold both ladders at maximum until the card returns. That is the designed
# response, not a fault.
#
#   sudo egpu-enable.sh              activate: gate, slot, wait for the link
#   sudo egpu-enable.sh --status     report gate and slot, change nothing
#   sudo egpu-enable.sh --disable    deactivate: park the slot, close the gate
#   sudo egpu-enable.sh --timeout 90
set -uo pipefail

EGPU_PCI="${EGPU_PCI:-0000:03:00.0}"
TIMEOUT=60
ACTION=enable

while [ $# -gt 0 ]; do
  case "$1" in
    --status)  ACTION=status; shift ;;
    --disable) ACTION=disable; shift ;;
    --timeout) TIMEOUT="${2:-60}"; shift 2 ;;
    -h|--help) sed -n '2,53p' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

# The platform device is reachable by two paths depending on kernel version.
WMI=''
for d in /sys/bus/platform/devices/asus-nb-wmi /sys/devices/platform/asus-nb-wmi; do
  [ -d "$d" ] && { WMI="$d"; break; }
done
[ -n "$WMI" ] || {
  echo "egpu-enable: asus-nb-wmi platform device not found." >&2
  echo "  Is the asus_wmi / asus-nb-wmi module loaded? (modprobe asus_nb_wmi)" >&2
  exit 3
}
GATE="$WMI/egpu_enable"
CONN="$WMI/egpu_connected"

[ -e "$GATE" ] || {
  echo "egpu-enable: $GATE does not exist — this kernel's asus-nb-wmi does not" >&2
  echo "  expose the eGPU gate. Without it the XG Mobile cannot be enabled in" >&2
  echo "  software; check for a newer kernel." >&2
  exit 3
}

rd() { cat "$1" 2>/dev/null || echo '?'; }

# Print the hotplug slot directory that carries EGPU_PCI, or nothing.
# Two tiers, because enabling has to find the slot while the card is absent.
slot_dir() {
  [ -n "${EGPU_SLOT_DIR:-}" ] && { printf '%s' "$EGPU_SLOT_DIR"; return 0; }
  local d addr real dom bus sec sub
  # TIER 1 — the card is on the bus: its real sysfs path contains the
  # address of every bridge above it, the slot's included. Exact.
  real=$(readlink -f "/sys/bus/pci/devices/${EGPU_PCI}" 2>/dev/null)
  if [ -n "$real" ] && [ -d "$real" ]; then
    for d in /sys/bus/pci/slots/*/; do
      addr=$(cat "$d/address" 2>/dev/null) || continue
      case "$real" in *"/${addr}."*) printf '%s' "$d"; return 0 ;; esac
    done
  fi
  # TIER 2 — the card is absent. Find the bridge whose bus range CONTAINS
  # the card's bus and sits closest to the root, then match the slot by
  # that bridge's secondary bus. Root ports do not come and go with the
  # dock, so this works with the gate shut.
  dom=${EGPU_PCI%%:*}
  bus=$((16#$(printf '%s' "$EGPU_PCI" | cut -d: -f2)))
  local best_sec=256 best_addr=''
  for d in /sys/bus/pci/devices/${dom}:*/; do
    [ -e "$d/secondary_bus_number" ] || continue
    sec=$(cat "$d/secondary_bus_number" 2>/dev/null) || continue
    sub=$(cat "$d/subordinate_bus_number" 2>/dev/null) || continue
    [ "$bus" -ge "$sec" ] && [ "$bus" -le "$sub" ] || continue
    [ "$sec" -lt "$best_sec" ] && {
      best_sec=$sec
      best_addr=$(printf '%s:%02x:00' "$dom" "$sec")
    }
  done
  [ -n "$best_addr" ] || return 1
  for d in /sys/bus/pci/slots/*/; do
    addr=$(cat "$d/address" 2>/dev/null) || continue
    [ "$addr" = "$best_addr" ] && { printf '%s' "$d"; return 0; }
  done
  return 1
}

connected="$(rd "$CONN")"
gate="$(rd "$GATE")"
on_bus=$([ -d "/sys/bus/pci/devices/${EGPU_PCI}" ] && echo yes || echo no)

if [ "$ACTION" = status ]; then
  printf 'egpu_connected = %s   (1 = dock physically attached)\n' "$connected"
  printf 'egpu_enable    = %s   (1 = PCIe interface enabled)\n' "$gate"
  printf 'on PCI bus     = %s   (%s)\n' "$on_bus" "$EGPU_PCI"
  SLOT="$(slot_dir || true)"
  if [ -n "$SLOT" ]; then
    # `adapter` is the honest indicator; `power` reads 1 whatever happened,
    # because this slot has no power controller (FINDINGS s19).
    printf 'slot adapter   = %s   (1 = something enumerated in the slot)\n' \
      "$(rd "$SLOT/adapter")"
    printf 'slot power     = %s   (no power controller — always reads 1)\n' \
      "$(rd "$SLOT/power")"
    printf 'slot           = %s   (address %s)\n' \
      "$(basename "$SLOT")" "$(rd "$SLOT/address")"
  else
    printf 'slot           = ?   (no hotplug slot resolved for %s)\n' "$EGPU_PCI"
  fi
  if [ "$connected" = 1 ] && [ "$gate" != 1 ]; then
    printf '\n  Dock attached but the GATE IS CLOSED. Run: sudo egpu-enable.sh\n'
  elif [ -n "$SLOT" ] && [ "$(rd "$SLOT/power")" = 0 ]; then
    printf '\n  Gate open but the SLOT IS PARKED. Run: sudo egpu-enable.sh\n'
  fi
  exit 0
fi

[ "$(id -u)" -eq 0 ] || { echo "egpu-enable: run with sudo" >&2; exit 1; }

if [ "$ACTION" = disable ]; then
  # PARK THE SLOT FIRST. Unconfiguring the devices while the gate is still
  # open is the orderly way down; closing the gate under an enumerated card
  # leaves a stale device behind.
  SLOT="$(slot_dir || true)"
  if [ -n "$SLOT" ]; then
    # WRITING 0 HERE UNCONFIGURES THE DEVICES. It does NOT latch a power
    # state, and the attribute does not read back 0 afterwards: this slot
    # has no power controller (pciehp reports PwrCtrl-), so there is no
    # slot power for pciehp to hold down. MEASURED 2026-12-02 — the write
    # succeeded, 0000:03:00.0 left the bus, `adapter` went 1 -> 0, and
    # `power` still read 1. See FINDINGS s19.
    #
    # THE EVIDENCE IS THE CARD LEAVING THE BUS, not the value in the file.
    echo 0 > "$SLOT/power" 2>/dev/null || true
    gone=no
    n=0
    while [ "$n" -lt 20 ]; do
      [ -d "/sys/bus/pci/devices/${EGPU_PCI}" ] || { gone=yes; break; }
      n=$((n+1)); sleep 0.5
    done
    if [ "$gone" = yes ]; then
      echo "egpu-enable: slot $(basename "$SLOT") unconfigured — ${EGPU_PCI} left the bus"
    else
      echo "egpu-enable: WARNING ${EGPU_PCI} still on the bus after the slot write" >&2
    fi
  else
    echo "egpu-enable: no hotplug slot resolved — closing the gate only" >&2
  fi
  echo 0 > "$GATE" || { echo "egpu-enable: write failed" >&2; exit 1; }
  echo "egpu-enable: gate closed (egpu_enable=0)"
  echo "egpu-enable: dock deactivated. The thermal daemon will hold both"
  echo "             ladders at maximum while the eGPU sensors are gone."
  exit 0
fi

# --- enable -----------------------------------------------------------------
# Refuse to open the gate with no dock attached. Writing it is not known to
# be harmful, but enabling an interface for hardware that is not there is
# not a thing to do silently, and the failure would surface later as a
# confusing "enabled but never enumerates".
if [ "$connected" != 1 ]; then
  echo "egpu-enable: egpu_connected=${connected} — no dock attached. Nothing to enable." >&2
  echo "  Connect the XG Mobile first, then re-run." >&2
  exit 4
fi

if [ "$gate" = 1 ] && [ "$on_bus" = yes ]; then
  echo "egpu-enable: already enabled and on the bus (${EGPU_PCI})"
  exit 0
fi

if [ "$gate" != 1 ]; then
  echo "egpu-enable: opening the gate (egpu_enable 1)"
  # THE WRITE'S EXIT STATUS IS NOT EVIDENCE. This attribute reports
  # "write error: Input/output error" on a write that TOOK EFFECT - the
  # EC acknowledges late and the shell sees EIO. Measured on this host
  # 2026-12-02: the write errored, and the very next read returned 1.
  # Treating EIO as fatal aborted before the slot was asserted and before
  # the link was waited for, which made egpu-enable.service fail at boot
  # on a gate that had in fact opened.
  #
  # So: write, ignore the status, then BELIEVE THE ATTRIBUTE. Same rule as
  # the dock fan - trust the hardware's own readback, not the request.
  echo 1 > "$GATE" 2>/dev/null || true
  settled=''
  n=0
  while [ "$n" -lt 10 ]; do
    settled="$(rd "$GATE")"
    [ "$settled" = 1 ] && break
    n=$((n+1)); sleep 0.3
  done
  if [ "$settled" != 1 ]; then
    echo "egpu-enable: $GATE did not take — reads '${settled}' after the write" >&2
    exit 1
  fi
  echo "egpu-enable: gate open (egpu_enable=1)"
else
  echo "egpu-enable: gate already open but card not on the bus — waiting for the link"
fi

# THEN the physical interface. After the gate, because the gate is what
# permits the link to train at all; a slot powered up behind a closed gate
# has nothing to train against.
SLOT="$(slot_dir || true)"
if [ -n "$SLOT" ]; then
  # Asserted unconditionally and quietly. `power` reads 1 even when the
  # slot is unconfigured, so its value cannot tell us whether this is
  # needed - and writing 1 to an already-up slot is harmless.
  echo 1 > "$SLOT/power" 2>/dev/null || true
  echo "egpu-enable: slot $(basename "$SLOT") asserted (adapter=$(rd "$SLOT/adapter"))"
else
  echo "egpu-enable: no hotplug slot resolved for ${EGPU_PCI} — relying on the gate alone" >&2
fi

# --- wait for the link ------------------------------------------------------
# Link training plus enumeration plus amdgpu bind is seconds, not instant.
# Poll rather than sleeping a fixed guess.
deadline=$(( $(date +%s) + TIMEOUT ))
while :; do
  if [ -d "/sys/bus/pci/devices/${EGPU_PCI}" ]; then
    drv="$(basename "$(readlink -f "/sys/bus/pci/devices/${EGPU_PCI}/driver" 2>/dev/null)" 2>/dev/null)"
    if [ -n "$drv" ] && [ "$drv" != "." ]; then
      echo "egpu-enable: link up, ${EGPU_PCI} enumerated, driver=${drv}"
      exit 0
    fi
  fi
  [ "$(date +%s)" -ge "$deadline" ] && {
    echo "egpu-enable: TIMEOUT after ${TIMEOUT}s — gate is $(rd "$GATE"), card $( [ -d "/sys/bus/pci/devices/${EGPU_PCI}" ] && echo 'on bus but unbound' || echo 'not on the bus')" >&2
    echo "  Check: journalctl -k -b | grep pciehp" >&2
    exit 1
  }
  sleep 1
done
