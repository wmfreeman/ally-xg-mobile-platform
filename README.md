# ally-xg-mobile-platform

Rebuilds an **ASUS ROG Ally (Z1 Extreme) + XG Mobile eGPU** box from a fresh
Ubuntu install back to a working, thermally-safe inference platform.

Clone it onto a newly-imaged machine, run one script, reboot once, and the
host is back: fan authority installed and enabled, OverDrive unlocked, ROCm
and Vulkan in place, llama.cpp built for both GPUs, and the eGPU handled
correctly whether the dock is attached at boot or plugged in later.

```bash
git clone https://github.com/<you>/ally-xg-mobile-platform.git
cd ally-xg-mobile-platform
sudo ./install.sh
```

Run it **from your own account via sudo**, not as root — several stages need
to know which human account owns the `render`/`video` groups and the
llama.cpp checkout.

---

## Why this repo exists

On **2026-08-07** the host hard-powered-off mid-inference:

```
amdgpu 0000:03:00.0: ERROR: GPU over temperature range(SW CTF) detected!
amdgpu 0000:03:00.0: ERROR: System is going to shutdown due to GPU SW CTF!
```

SW CTF debounces 50 ms and then calls `orderly_poweroff()` on the **host** —
no throttle stage, no GPU-only reset. The cause was two **capped** fan
curves, not slow ones:

| Surface | Cap as shipped |
|---|---|
| Ally `asus_custom_fan_curve` | `cpu_fan` 66/255 (26 %), `gpu_fan` 2/255 |
| XG Mobile dock | `table[2]` flat at 34/255; `table[3]` reaches 87/255 (34 %) only at 98 °C — two degrees under the CTF |

Everything here exists so that cannot happen again. The centerpiece is a
daemon that owns every thermal knob on the box and re-asserts on a loop.

---

## What gets installed

| Stage | What it does |
|---|---|
| `00-preflight` | Read-only. Proves this is the right platform; refuses to install something inert. |
| `10-packages` | Build toolchain, Vulkan runtime + `vulkaninfo`, `linux-firmware`, utilities. |
| `15-drivers` | Verifies the in-tree modules and amdgpu firmware blobs. Installs nothing but firmware. |
| `20-rocm` | ROCm 7.2.4 from AMD's apt repo; adds you to `render` + `video`. |
| `30-kernel-params` | `amdgpu.ppfeaturemask=0xfff7ffff` via GRUB. **Needs a reboot.** |
| `40-thermal` | SystemThermalDaemon → `glados-thermal.service`, enabled at boot. |
| `45-egpu-attach` | Role resolver + platform tools; removes legacy udev rules. |
| `50-llama` | llama.cpp, pinned, built for HIP (`gfx1031;gfx1103`) **and** Vulkan. |
| `60-verify` | Read-only pass/fail over the whole platform. |

```bash
sudo ./install.sh --list          # show stages
sudo ./install.sh --only 40       # one stage
sudo ./install.sh --from 40       # stage 40 onward
sudo ./install.sh --skip 50       # everything but the long build
sudo ./install.sh --verify        # read-only health check
sudo ./install.sh --uninstall     # remove the daemon, restore factory curves
```

Every stage is independently re-runnable. Re-running a completed stage
reports `[skip]` rather than repeating work.

---

## Drivers and firmware

**There is no driver to install.** Every driver this platform needs is an
in-tree kernel module shipping with `linux-image`:

| Module | Provides |
|---|---|
| `amdgpu` | both GPUs |
| **`asus_nb_wmi`** | the `asus` hwmon (fan RPM), **`asus_custom_fan_curve`** (the only way to set the Ally curve), **and `egpu_enable`** (the PCIe gate) |
| `asus_wmi` | the generic half of the above |
| `asus_armoury` | newer ROG attributes |
| `hid_asus` | N-KEY device |

No DKMS, no out-of-tree build, no vendor package. `asus_nb_wmi` carries three
things this platform cannot work without, which is why stage 15 checks it
explicitly rather than assuming it loaded.

**Firmware is a separate package and is genuinely fatal if missing.** amdgpu
loads signed blobs from `/lib/firmware/amdgpu/` at probe:

| GPU | Blob family |
|---|---|
| eGPU — Navi 22 | `navy_flounder_*` |
| iGPU — Phoenix | `gc_11_0_1_*` |

Without them the card enumerates on the bus and then **fails to initialise** —
a different and more confusing failure than the card not being there. Stage 10
installs `linux-firmware`; stage 15 verifies both families are actually present
and checks the boot log for load failures.

Stage 15 also catches the silent killer: a **blacklisted** `asus_wmi` /
`asus_nb_wmi`. That failure is total and says nothing in the journal — no fan
curve, no gate, no explanation.

> **Kernel version.** Validated on **7.0.0-34-generic**, and running on
> **7.0.0-44-generic** as of 2026-12-01. A stock Ubuntu 24.04
> install ships 6.8. Stage 15 tests for the *attributes* rather than trusting a
> version number; if `egpu_enable` or `asus_custom_fan_curve` is absent, it
> tells you to install `linux-generic-hwe-24.04` and re-run.

## The thermal daemon

Installed as `glados-thermal.service`, control socket
`/run/glados-thermal.sock` (root:*group*, 0660).

It is the **single owner** of: the Ally's `cpu_fan` + `gpu_fan`
(`asus_custom_fan_curve`), the XG Mobile dock fan (USB HID report `0x5E` on
the ITE 8910, usage page `0xFF31`/`0x80`), the platform profile, and the
eGPU's runtime PM.

### Two cooling surfaces, two ladders

The seam is **not** "CPU fan vs GPU fan". The Ally's two fans cool *one
package* (the Z1 Extreme, GPU on the same die), so they are never split from
each other. The genuinely independent surface is the **dock**, cooling the
eGPU in its own enclosure:

| Ladder | Fans | Driven by |
|---|---|---|
| `ally` | `pwm1` + `pwm2` on `asus_custom_fan_curve` | CPU Tctl (k10temp) and its rate of rise |
| `dock` | XG Mobile over HID `0x5E` | eGPU `power1_average`, `gpu_busy_percent`, edge, junction, and their rates |

Both are instances of one parameterised mechanism. Ascent is **total and
immediate**; descent is **gated and slow** (60 s dwell per rung, plus a
quiet-hold). That asymmetry is the whole safety argument, and it is why the
fans run hard for several minutes after a dock attach before settling.

### The floor is structural

Fans never stop. `floor_duty = 45`, and `never_stops()` / `clamp_to_floor()`
are deliberately **unreachable from the config** — `install_config()`
re-proves them on the built ladder and *refuses* rather than installs. A
config can move the floor; it cannot remove it.

Measured resting floor on this platform: **dock PWM 131 (~51 %), Ally
3900 rpm**.

### Performance profiles

Four profiles, switched live over the control socket. The axis is **not the
curves** — it is *what evidence is allowed to force the fans to maximum*.

The ladder was tuned for inference, where a 14B spin-up puts 160 W into the
dock in seconds: by the time a thermometer has moved, the heat is already in
the heatsink, so it pre-empts on **load** and goes to the top before any
temperature confirms it. That bet is right for inference and wrong for a game,
which draws a steady moderate load with a slow ramp.

| evidence → maximum | passive | balanced | aggressive | inference |
|---|---|---|---|---|
| control sensor unreadable | ✓ | ✓ | ✓ | ✓ |
| emergency ceiling exceeded | ✓ | ✓ | ✓ | ✓ |
| temp above the current rung's bar | ✓ | ✓ | ✓ | ✓ |
| rate of rise | — | ✓ | ✓ | ✓ |
| significant load (power/busy/Tctl) | — | — | ✓ | ✓ |
| an engine process appeared | — | — | — | ✓ |

**The first three rows are the safety switch and no profile can turn them
off.** They are deliberately absent from every profile's ascent set. A profile
tunes how *eager* the daemon is; it never decides whether the daemon answers a
card that is genuinely too hot.

Each profile also moves both power levers, and shifts where the ladder rests:

| | ladder offset | APU `platform_profile` | eGPU `pp_power_profile_mode` | guard |
|---|---|---|---|---|
| `passive` | +6 °C | `quiet` | `2 POWER_SAVING` | — |
| **`balanced`** *(default)* | +3 °C | `balanced` | `0 BOOTUP_DEFAULT` | — |
| `aggressive` | 0 °C | `performance` | `1 3D_FULL_SCREEN` | — |
| `inference` | 0 °C | `performance` | `5 COMPUTE` | **armed** |

A higher offset lets the ladder sit on a quieter rung up to a higher
temperature. `aggressive` and `inference` carry **offset 0** — exactly the
measured ladder, unshifted.

> **`rung 0` is `MAX_CURVE` in every profile, byte for byte**, and
> `_assert_ladder()` proves it on every candidate. "Passive" can never mean
> "cannot be cooled". `floor_duty`, `never_stops()` and the dock's junction
> ceiling are identical in all four and unreachable from a profile.

> **The offsets are DERIVED, not measured.** The committed thresholds are
> measured; shifting them uniformly preserves ordering and spacing, but the
> shifted values have not themselves been swept. They are deliberately small
> for that reason.

The selection **persists across a reboot** (`/var/lib/ally-platform/profile`).
Every surface still boots at rung 0, so a hot boot has the whole fan range
available regardless of which profile is restored.

```bash
ally-platform                      # interactive menu
ally-platform status               # profile, both ladders, guard, sensors
ally-platform profile inference    # switch live; no restart, no sudo
```

### Boot ordering

The daemon is ordered `After=systemd-modules-load.service basic.target` —
**deliberately not** `After=multi-user.target`, which is what it shipped with.
That target waits for everything wanted by it, including
`systemd-networkd-wait-online` (measured at 2 min on this host, and it fails),
so the fans ran on the **firmware curve** — the one that powered this host off
— for 139 s of every boot. A thermal governor must not be ordered behind the
network. `WantedBy=multi-user.target` stays: that is enablement, not ordering.

`egpu-enable.service` still runs first, since its `Before=` also buys the
shutdown order the dock park depends on. It costs ~28 s, almost all of it
inside one blocking `echo 1 > egpu_enable` — the EC accepts the write
eventually. Realistic start for the fan daemon is ~40 s. See FINDINGS §20.

### Tuning

Edit `/etc/system-thermal-daemon.conf`, then
`sudo systemctl restart glados-thermal`. A bad file is refused **loudly**
and the compiled-in defaults run — check the journal for `CONFIG REFUSED`.
Reinstalling never overwrites an existing config.

> **Deployed names are load-bearing.** The socket path is compiled into the
> daemon, and external consumers connect to it by that exact path. Renaming
> the unit without rebuilding the daemon and every consumer gives you a host
> whose fans run but whose tools cannot see them.

---

## How eGPU attach actually works

Three separate conditions. Confusing any two of them wastes an afternoon.

### 1. Physically attached — `egpu_connected`

`asus-nb-wmi` exposes a read-only `egpu_connected`. When it reads `1` the
dock is plugged in and powered, and its fan HID enumerates over USB. **This
says nothing about the PCIe link.**

### 2. Gate open — `egpu_enable`

`/sys/bus/platform/devices/asus-nb-wmi/egpu_enable` is **writable**, and must
be `1` for the PCIe interface to come up at all. It does **not persist across
a reboot**. Observed on this host:

```
19:57:49  pciehp: Slot(0): Card present   ← dock attached at boot
19:57:49  pciehp: Slot(0): No link        ← but the gate was closed
20:00:36  pciehp: Slot(0): Link Up        ← after egpu_enable=1
20:00:36  pci 0000:03:00.0: [1002:73df]   ← card enumerates, amdgpu binds
```

So a box rebooted with the dock attached comes back with the dock powered,
its fan spinning, `egpu_connected=1` — and **nothing on the PCI bus**. That
is the most confusing state this platform has.

```bash
sudo egpu-enable.sh              # activate: gate, slot, wait for the link
sudo egpu-enable.sh --status     # report only, change nothing
sudo egpu-enable.sh --disable    # deactivate: park the slot, close the gate
```

### 2b. The physical interface — the hotplug slot

The gate is necessary but not sufficient. A second lever powers the physical
interface:

```
/sys/bus/pci/slots/<slot>/power      1 = up, 0 = down
```

The order is **not symmetric**, and that is the point:

```
activate    egpu_enable = 1   then   slot power = 1   then wait for the link
deactivate  slot power  = 0   then   egpu_enable = 0
```

The gate goes first going up, because a slot powered up behind a closed gate
has nothing to train against. Going down the slot is parked first, so the
devices are unconfigured in an orderly way — closing the gate under a
still-enumerated card is what leaves a stale device behind.

> **Never hardcode the slot name.** `pciehp` names the slot by number
> (`/sys/bus/pci/slots/0/`); `acpiphp` names it by address
> (`/sys/bus/pci/slots/0000:01:00/`). Both drivers load here and `pciehp` wins,
> so it is `0` — but the **name is driver-assigned and the address is the
> identity**. The same lesson as the GPU index, pointing the other way.
> `slot_dir()` resolves it from the card's sysfs path when the card is present,
> and from the root port's `secondary_bus_number` when it is not — which is
> exactly when activation needs it. See FINDINGS §19.

> **Deactivating makes the machine loud.** Parking the slot takes the eGPU's
> hwmon with it, and the daemon's interlock is built on those sensors — so it
> correctly holds **both** ladders at maximum until the card returns. Designed
> response, not a fault.

> **`slot power` always reads 1.** This slot has no power controller
> (`pciehp: ... PwrCtrl- ...`), so writing `0` unconfigures the devices but
> latches nothing — measured. The honest indicator is `adapter` (and whether
> the card is on the bus), which is what `--status` leads with. FINDINGS §19.

> **The gate write reports `EIO` on a write that worked.** The EC acknowledges
> late; the attribute reads back `1` regardless. `egpu-enable.sh` ignores the
> write's exit status and re-reads the attribute — the same rule the dock fan
> follows. Treating that error as fatal made the boot unit fail on a gate that
> had opened.

### 2c. Clean shutdown parks the dock

`egpu-enable.service` carries `ExecStop=-/usr/local/bin/egpu-enable.sh
--disable`, so a clean stop — including system shutdown and reboot — parks the
slot and closes the gate rather than letting the dock lose power underneath an
enumerated card.

The shutdown *order* comes free from the existing `Before=glados-thermal.service`:
systemd stops units in reverse dependency order, so the thermal daemon stops
first (its `bye()` releases both fan surfaces) and only then is the dock
parked. Parking first would pull the sensors out from under a daemon still
governing on them.

This also runs on `systemctl stop`/`restart` of that unit, so reinstalling
stage 45 parks the dock and then reactivates it.

---

## Managing displays

`ally-platform` → **Manage Displays** lists every connector with its owning
GPU, state, and EDID byte count, and sets any of them to **On**, **Off** or
**Detect**.

```
   #   connector    owner            status        enabled   EDID     note
   1   DP-1         XG Mobile dock   disconnected  disabled  -
   2   HDMI-A-1     XG Mobile dock   disconnected  disabled  -
 * 11  eDP-1        Ally internal    connected     enabled   128B     real  console
```

These three states are the **DRM force mechanism** — writing to a connector's
`status` overrides what the kernel detected:

| state | effect |
|---|---|
| `on` | force "connected" even with no EDID — for a display or KVM the kernel cannot probe |
| `off` | force "disconnected", which disables the output |
| `detect` | drop the override, back to automatic probing |

It is **kernel-level, so it works headless** — unlike "primary" and "extended",
which are compositor concepts and need a display server this box does not run.

> **Forced and real read the same.** A later read of `status` returns the
> *forced* value with no flag to say so; there is no sysfs attribute that
> distinguishes them. EDID is the tell, which is why the byte count is a
> column: `connected` with **no** EDID means forced, and `disconnected` **with**
> EDID means forced off while something is actually plugged in. (Read that file
> rather than `stat` it — sysfs reports size 0 whatever the contents.)

> **Turning off the last display is guarded.** The TTY console is a framebuffer
> on one card — here `card2`, the iGPU, which is `boot_vga=1`. Forcing off the
> only connected, enabled output on that card leaves nothing to look at,
> including no way to watch a boot that fails, so the menu demands a typed
> `yes` and names the consequence first.

**The console does not follow the eGPU.** `fb0` belongs to the iGPU; the eGPU
has its display core up (DCN 3.0, DMUB loaded) but no framebuffer of its own,
because nothing is connected to it. Disabling `eDP-1` alone therefore gives a
console rendering into a disabled output — visible nowhere. Moving it properly
needs a framebuffer on the eGPU (plug something into its DisplayPort or
`HDMI-A-1`) plus `fbcon=map:1` on the cmdline. Recommended instead: leave the
internal panel as the recovery console and let the compositor claim the dock's
output.

> **Connector names are not stable across reboots.** Measured: the dock's
> DisplayPort was `card1-DP-1` before one reboot and `card0-DP-9` after it — and
> `DP-1` then belonged to the *iGPU*. So never persist a connector name: not in
> a `video=` kernel parameter, not in `gamescope --prefer-output`, not in a unit
> file. Resolve it from the **PCI address** at runtime, which is what
> `ally-platform display` does and why it survived the renumber unchanged.
> FINDINGS §21.

`egpu-enable.service` is installed and enabled by stage 45 so this happens
at boot, ordered before the thermal daemon. It exits cleanly when no dock is
attached.

> **A bus rescan does not help.** `echo 1 > /sys/bus/pci/rescan` re-runs
> enumeration over links that are *already up*; it cannot train a link the
> firmware is holding down. The gate is the lever, not the rescan. With the
> gate closed, buses 01–05 — the dock's reserved window under root port
> `00:01.1` — are simply empty.

### 3. Awake — runtime PM

Once enumerated the card returns with runtime PM `auto`, drops to **D3cold**
at idle, and every hwmon attribute then returns `EBUSY` — indistinguishable
from a dead sensor, and it stops the fan being pre-spun before load arrives.

The daemon fixes this **on a loop, not once**: every 10 s tick it re-asserts
`power/control=on` and re-detects the dock HID. This one needs nothing
installed and heals itself within a tick.

**There is deliberately no udev rule for the fan.** Older installers shipped
one that restarted the thermal service on hotplug; once the re-assert loop
existed it bought nothing, cost a curve gap while the unit bounced, and
hardcoded a unit name that was wrong wherever the daemon ran under another.
Stage 45 *removes* any such rule left behind.

---

## Never hardcode a GPU index

HIP and Vulkan enumerate devices in **different orders**, and neither is
stable across reboots or hotplug.

Measured on this host on **2026-08-08**:

| Role | HIP | Vulkan |
|---|---|---|
| `egpu` | 0 | 1 |
| `igpu` | 1 | 0 |

Measured again on **2026-09-28**, after a reboot:

| Role | HIP | Vulkan |
|---|---|---|
| `egpu` | **1** | 1 |
| `igpu` | **0** | 0 |

The eGPU moved from HIP index 0 to 1, and the two backends — previously
inverted relative to each other — happened to agree. Anything that had
persisted `HIP_VISIBLE_DEVICES=0` would have silently landed on the 4 GiB
iGPU and OOMed a 14B model in the most confusing way available.

**A role's identity is its gfx target + PCI address, resolved per launch:**

```
egpu -> gfx1031 @ 0000:03:00.0   (RX 6850M XT, 12 GiB)
igpu -> gfx1103 @ 0000:09:00.0   (Radeon 780M,   4 GiB)
```

```bash
gpu_resolve.sh egpu check                      # identity + both indices
HIP_VISIBLE_DEVICES=$(gpu_resolve.sh egpu index)      ~/llama.cpp/build/bin/llama-cli ...
GGML_VK_VISIBLE_DEVICES=$(gpu_resolve.sh egpu vkindex) ~/llama.cpp/build-vk/bin/llama-cli ...
```

`lib/gpu_roles.py` is the Python equivalent, installed to
`/usr/local/lib/ally-platform/`. It verifies **both** halves of the identity
and raises `GpuRoleUnavailable` loudly with no fallback — the `egpu` role
quietly landing on the iGPU is exactly the failure it exists to prevent.

Set **`HIP_VISIBLE_DEVICES` only.** It and `ROCR_VISIBLE_DEVICES` *compose*:
ROCR filters first and reindexes the survivor to 0, then HIP asks for index 1
of a one-device list. Setting both works by accident whenever the target is
index 0, which is how it survives casual testing.

---

## Tools

| Command | What it tells you |
|---|---|
| **`ally-platform`** | **The front door.** Interactive menu — Change Profile, Activate/Deactivate dock, Manage Displays, Status — or non-interactively `status`, `profile [<name>]`, `dock status\|on\|off`, `display [<conn> <on\|off\|detect>]`, `guard -- <cmd>`. Owns no policy; wraps the tools below. Renderers live in `lib/ally_status.py` and `lib/ally_display.py`. |
| `egpu-enable.sh` | Activates the dock: firmware gate **and** hotplug slot, then waits for link-up. `--status` (also reports slot power), `--disable` (parks the slot, then closes the gate), `--timeout N`. |
| `egpu-status.sh` | One screen: gate, PCI, driver, render nodes, ROCm/Vulkan, both fan ladders, thermals. No root. |
| `egpu-wait.sh [secs]` | Blocks until the card is genuinely ready (4 independent checks). Exit 1 on timeout. Writes nothing. |
| `gpu_resolve.sh <role> <verb>` | `index`, `vkindex`, `gfx`, `pci`, `render`, `check`, `vkcheck`. |
| `gpu-watch.sh [out.csv]` | Per-second telemetry during a live run. |
| `thermal-guard.sh <cmd>` | Runs a job under an **edge**-temperature guard that SIGSTOPs it while the card is hot. Armed only by the `inference` profile; thresholds come from the daemon. `--force` to guard regardless. |
| `xgm-fan.py`, `xgm-fan-probe.py`, `xgm-fan-hold.py` | Direct dock HID tools — diagnostics only. |

> The dock tools write to the same fan the daemon owns. Using them while the
> daemon runs makes you a second controller on one knob — the failure mode
> this project has hit twice. Stop the service first, or stick to
> `egpu-status.sh`.

---

## Verifying a rebuild

```bash
sudo ./install.sh --verify
```

Checks the unit is **enabled** (not just running), the config was accepted,
the socket answers, `ppfeaturemask` actually took, ROCm and Vulkan enumerate,
group membership, tools on PATH, no legacy udev rule, and both llama.cpp
binaries exist.

eGPU-dependent checks report **SKIP**, never FAIL, when the dock is
detached — the platform is expected to be correct with the dock off.

---

## Tests

The ladder logic is tested **offline** — no hardware, no root, no dock. The
suite builds a fake `/sys` and `/proc` in a tmpdir, replaces the clock, and
drives the real governor through it, so every gate is exercised on *both*
surfaces (the `surface` fixture is parameterised over `ally` and `dock` —
that parameterisation *is* the assertion that the machinery is shared).

```bash
python3 -m venv .venv && .venv/bin/pip install pytest
.venv/bin/python -m pytest tests/ -q
```

| File | Pins |
|---|---|
| `tests/test_thermal_daemon_ladder.py` | Descent gating, hysteresis, dwell, backoff, closed-loop verification, the coupling, and the structural floor — including `no_rung_on_either_surface_can_reach_zero` and `even_a_zeroed_curve_cannot_stop_a_fan`. |
| `tests/test_thermal_daemon_config.py` | The shipped `.conf` parses, passes its own validator, states every compiled-in tunable, and equals the compiled defaults exactly. A bad floor is refused, loudly, and the defaults run. |
| `tests/test_thermal_daemon_profiles.py` | Every profile, on both surfaces. Chiefly the **negatives**: no profile can lower `rung 0`, lower the floor, move the junction ceiling, or stop the daemon answering an unreadable sensor / a ceiling excursion / a temperature over the rung's bar. Plus that switching twice cannot compound the ladder offset. |
| `tests/test_guard_calibration_agreement.py` | `thermal-guard.sh`'s fallback thresholds equal the daemon's `GUARD_INFERENCE`, it still gates on edge, and it still fails closed. Two copies of one calibration, held identical. |

The safety properties this project exists to hold are **named tests**, not
comments. `test_a_junction_excursion_forces_the_dock_top_not_one_rung` is the
eGPU over-temperature switch; `test_the_floor_is_the_operators_swept_choice_on_both_surfaces`
is the measured resting floor. Changing a threshold without changing a test
means one of the two is wrong.

---

## Known traps

- **The dock can be attached and still invisible.** `egpu_enable` does not
  survive a reboot. If `lspci` shows no `03:00.0` but the dock is plugged in
  and its fan is running, the gate is closed — `sudo egpu-enable.sh`. A PCI
  rescan will not fix it. `egpu-enable.service` handles this at boot; it is
  the thing to check first if the card is missing after a rebuild.
- **Reboot after stage 30.** Until `ppfeaturemask` takes, `power1_cap` reads
  `min == max == 165 W` and `pp_od_clk_voltage` is absent. The limits look
  hard-locked by the vBIOS when they are locked by a *default*.
- **Log out after install.** `render`, `video` and the socket group only
  apply on next login. Symptom: HIP and Vulkan both report "no device" for
  you while root sees the card perfectly.
- **gfx1031 is not on AMD's supported list.** It works on ROCm 7.2.4 with
  **no** `HSA_OVERRIDE_GFX_VERSION` — verified on the running host. That is a
  property of this version, not a guarantee. If a ROCm bump breaks
  enumeration, try `HSA_OVERRIDE_GFX_VERSION=10.3.0` and record the result.
- **hwmon indices move** across reboots and hotplug. Always resolve by PCI
  address, never by `hwmonN`.
- **Don't trust a dock fan readback.** `SetFanCurve` writes the active curve,
  which `GetFanCurveTable` cannot read back. Trust the fan, not the readback.
  The curve is volatile — hence the re-assert loop.
- **There is no adjustable power cap on the eGPU.** `power1_cap` reads
  `min == max == default == 165 W` even with `ppfeaturemask=0xfff7ffff` in
  force and OverDrive unlocked, so the driver exposes no range to set. The
  eGPU's power lever is `pp_power_profile_mode` (amdgpu's semantic modes);
  `power_dpm_force_performance_level` stays at `auto` in every profile, since
  forcing it `low` pins the card to 300 MHz.
- **`ppt_*` is deliberately left alone.** Those read 5 while the APU was
  measured drawing 21 W, the units are undocumented, and whether RC71L
  firmware clamps an out-of-design value is unknown. `platform_profile` is the
  supported APU lever and is what the profiles move.
- **Both GPUs can serve concurrently, at a cost.** eGPU decode 35.4 → 27.7 t/s
  (−22 %), iGPU 82.2 → 79.9 t/s (−3 %); eGPU peak 54 °C / 162 W. They share
  PCIe and memory bandwidth.

---

## Layout

```
install.sh              orchestrator
lib/common.sh           shared helpers, platform constants
lib/gpu_roles.py        role resolver (Python)
stages/                 00-preflight … 60-verify
thermal/bin/            system-thermal-daemon.py
thermal/config/         system-thermal-daemon.conf (shipped defaults)
thermal/systemd/        glados-thermal.service, egpu-enable.service
bin/ally-platform       the CLI front door (menu + subcommands)
bin/                    platform tools → /usr/local/bin
lib/ally_status.py      status renderer  → /usr/local/lib/ally-platform
lib/ally_display.py     display poller   → /usr/local/lib/ally-platform
tests/                  offline test suite (no hardware, no root)
docs/FINDINGS.md        the measurements and dead ends behind every choice
docs/STEAM-RESEARCH.md  Steam/gamescope feasibility study (research only)
docs/THERMAL-GUARD.md   the inference-time guard
docs/HARDWARE-STATE.md  the captured state this repo reproduces
```

`docs/FINDINGS.md` is the real reference — it records what was measured,
what was tried and rejected, and why each number is the number. Read it
before changing any threshold.
