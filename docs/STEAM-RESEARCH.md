# Steam / gamescope on this platform — research, 2026-12-02

Research only. **Nothing here has been installed, configured or tested on this
host.** Every claim is graded, and the questions that need a *test* rather than
a search are listed at the end.

Goal, as stated: Steam reachable **remotely and locally in the same session**,
SSH to the OS as the backup path, Bluetooth headphones and an Xbox controller,
and the platform controls reachable from both a shell and Big Picture.

---

## 1. The verdict

There is **exactly one architecture** that satisfies "same session, local and
remote". It is not the obvious one, and the obvious one is broken:

```
  gamescope  --backend drm            (NOT headless)
      rendering on the eGPU           (--prefer-vk-device)
      scanning out on HDMI-A-1        (dummy plug, or injected EDID)
      launched from an autologin display-manager session
          |
          +-- local:  whatever is plugged into the dock's HDMI
          +-- remote: Sunshine, capturing that same KMS scanout
          +-- SSH:    untouched, always the backup
```

Local and remote are **not** mutually exclusive here. KMS capture reads the
scanout plane read-only, so a locally attached screen and a Moonlight client see
the same frames. This is how Bazzite streams its Game Mode. [OFFICIAL]

---

## 2. Three constraints force that shape

### 2.1 gamescope's DRM backend ties scanout to the render GPU

Read in gamescope 3.16.20 source (the version Ubuntu ships): the DRM backend
calls `vulkan_primary_dev_id()`, then `drmGetDeviceFromDevId()`, then opens
*that* card node. **There is no cross-GPU scanout path in the code.** [SRC]

Consequence for this box, which has two GPUs:

| | connectors | can gamescope render on the eGPU and display here? |
|---|---|---|
| eGPU `0000:03:00.0` | `HDMI-A-1`, `DP-9` | **yes** — same device |
| iGPU `0000:09:00.0` | `eDP-1` (internal panel), `DP-1`…`DP-8` | **no** |

So a session powered by the RX 6850M XT can only appear on the **dock's** outputs.
Playing on the Ally's internal screen means rendering on the Radeon 780M instead.
That is a hardware-shaped fork, not a configuration choice.

### 2.2 The headless backend does not work for Steam

`--backend headless` would have been the clean answer to "headless but remotely
accessible". It is reported broken:

- ValveSoftware/gamescope **#1984**, open since 2025-10-10, no maintainer reply,
  reproduced by two further users in May and June 2026: with
  `--backend headless -e -- steam -tenfoot -gamepadui`, **only the mouse cursor
  renders**. A June 2026 commenter reports the PipeWire stream staying empty.
  [FORUM]
- Independently, a Sunshine-adjacent project reports "Sunshine can't capture a
  headless Gamescope, and KMS capture grabbed the wrong output". [FORUM]
- A single January 2026 blog claims it works; the page could not be retrieved.
  [UNVERIFIED]

Headless also has no local output by definition (`--help`: "no window, no DRM
output"), so it could never satisfy the local half of the requirement.

### 2.3 Every screencopy-based remote tool is impossible, by design

Binary inspection of Ubuntu's gamescope 3.16.20: it contains **no**
`zwlr_screencopy_manager_v1`, no `ext_image_copy_capture_manager_v1`, no
virtual-pointer and no virtual-keyboard globals. Its only capture mechanism is
PipeWire ("Gamescope Pipewire Stream"). [BINARY]

wayvnc needs exactly those protocols. So **wayvnc into gamescope cannot work** —
it fails at startup, not at runtime. The same reasoning rules out `krfb`, `grim`,
`wf-recorder` and `wlr-randr`. `RustDesk` and `krfb` additionally need
`xdg-desktop-portal`, which gamescope does not provide. `waypipe` proxies
*clients*, not sessions, so it would create a different session.
`freerdp-shadow` on Ubuntu is X11-only. [BINARY/OFFICIAL]

`--expose-wayland` does not change this: it is about Wayland *game clients*, not
capture.

---

## 3. Against each stated requirement

| Requirement | Verdict |
|---|---|
| Steam remote **and** local, same session | **Achievable** — DRM backend + KMS capture. §2.1 forces it onto the dock's output. |
| Steam "headless" | **Not as gamescope's headless backend** (§2.2). "Headless" has to mean *no monitor physically present*, solved with a dummy plug or injected EDID — not gamescope's headless mode. |
| VNC to the window manager | **Not possible** (§2.3). The replacement is Sunshine/Moonlight, which is a stream, not a remote desktop. |
| SSH + console as backup | **Unaffected.** Nothing here touches it. |
| Bluetooth headphones + Xbox controller | **Achievable**, with caveats — §5. |
| Controls from CLI **and** Big Picture | **Achievable**, but *not* via Decky first — §6. |

---

## 4. Recommended build order

Each step is independently verifiable, and each one can fail without wasting the
previous.

1. **Prerequisites.** `dpkg --add-architecture i386` (Steam needs it; not enabled
   here). Install `bluez pipewire wireplumber pipewire-pulse libspa-0.2-bluetooth`.
2. **Get a connector with a mode on the eGPU.** Dummy HDMI plug (no software
   caveats) or `drm.edid_firmware=HDMI-A-1:edid/<blob>.bin`. **`HDMI-A-1` is the
   only safe target — see §7.1.** Verify with `ally-platform display`.
3. **gamescope alone, no Steam.** `gamescope --prefer-vk-device <egpu> -- vkcube`.
   Proves backend, seat access and output selection before Steam is involved.
4. **Steam inside gamescope** from a TTY. Then an autologin DM session (§4.1).
5. **Sunshine** `.deb`, KMS capture, verify the captured output is the right one.
6. **Bluetooth**, controller first (it already works wired, so BT is the delta),
   then A2DP.
7. **Control surface**: `zenity`/`yad` non-Steam shortcut. Decky only if that
   proves insufficient.

### 4.1 How the session is launched matters more than it looks

Two findings converge here, from separate research threads:

- gamescope's DRM backend needs a **seat** (wlroots/libseat → logind, then
  seatd). Started from a bare systemd service with no session, it cannot open
  `/dev/dri/card*`. [SRC/INFER]
- WirePlumber's Bluetooth monitor has a **seat-monitoring** step requiring
  logind (`monitor.bluez.seat-monitoring` needs `support.logind`). A session
  without a proper logind session may never show Bluetooth audio devices at all.
  [OFFICIAL, package config]

So an **autologin display-manager session** — a `.desktop` in
`/usr/share/wayland-sessions/`, which is what ChimeraOS, Bazzite and HoloISO all
use — is the right mechanism. A plain systemd user service risks breaking DRM
master *and* Bluetooth audio simultaneously. Ubuntu ships **no** gamescope
session files; ChimeraOS's `gamescope-session-plus` would be installed by hand,
along with its `steamos-update` / `steamos-session-select` / `jupiter-biosupdate`
**stubs**, without which Steam's own settings pages error. [OFFICIAL]

---

## 5. Bluetooth

### 5.1 The Xbox controller does not use `xpad` over Bluetooth

Over USB it is `xpad` — which is why the wired pad already works here
(`/dev/input/js0`, "Microsoft X-Box 360 pad"). Over **Bluetooth** it is a HID
device bound by `hid-microsoft`, which in kernel 7.0 carries explicit entries for
Xbox 1708, 1708_BLE, 1914, 1797 and 1797_BLE, each flagged `MS_QUIRK_FF`
(rumble only). [SRC, v7.0]

- **`xpadneo` is not required** for connect/input/rumble on 7.0. It adds correct
  mapping, trigger rumble, the Share button and battery.
- For **BLE** controllers (Series X|S) xpadneo's own docs say battery is *not* in
  sysfs and comes from bluez anyway — so no battery advantage there. [OFFICIAL]
- **`xpadneo` on kernel 7.0 is UNCONFIRMED.** v0.9.7 broke on 6.18/6.19, fixed in
  0.9.8+; latest is v0.10.5 (2026-10-19). No success *or* failure report on 7.0.
- It conflicts with `hid-microsoft`, **not** `xpad`, and its udev rules capture
  supported controllers *even while the module is unloaded* — undoing it requires
  uninstall, not unload. [OFFICIAL]

**Try mainline first.** Steam Input and SDL apply their own Xbox mappings, so
xpadneo may be unnecessary for a Steam-only session.

### 5.2 `bluetooth.disable_ertm=1` is obsolete

Upstream commit `98d2c3e17310` ("L2CAP: Try harder to accept device not knowing
options", 2020-12-08) landed in **v5.12** and lets Xbox controllers connect
without it; xpadneo removed its own ERTM patches in 2021 and the notes in 2022.
[SRC/OFFICIAL] Only reach for it if a controller loops on connect.

### 5.3 Audio: AAC is not available

From the file list of Ubuntu's `libspa-0.2-bluetooth` 1.6.2: SBC/SBC-XQ, aptX
(+HD/LL), LDAC, LC3, Opus, FastStream and G722 plugins are all shipped. There is
**no `libspa-codec-bluez5-aac.so`** — AAC is simply absent on Ubuntu 26.04, and
no apt package adds it. [BINARY] Matters for Apple-ecosystem headphones.

Also: `bluetooth.autoswitch-to-headset-profile` defaults to **true**, so anything
that opens a microphone (Steam voice chat) drops the headphones to HSP quality.
Override under `~/.config/wireplumber/wireplumber.conf.d/` if the mic is unwanted.

### 5.4 One radio, two devices — a real and unresolved risk

This host's adapter is a **MediaTek MT7922** combo (PCIe WiFi `14c3:0616`,
driver `mt7921e`; USB Bluetooth side `0489:e0f5`). Forum reports (Arch, Fedora)
describe choppy A2DP once an Xbox controller is also connected, and specifically
blame 2.4 GHz WiFi coexistence on combo adapters. No official source exists
either way. [FORUM]

**Unresolved on this box:** which band the WiFi is on. `iw` and `iwconfig` are not
installed and `wpa_cli` needs root. Resolve with:

```bash
sudo wpa_cli -i wlp6s0 status | grep -i freq      # 5xxx = 5 GHz, 24xx = 2.4 GHz
```

If it is 2.4 GHz, moving to 5 GHz is the cheapest mitigation. The documented
fallback is a second, dedicated USB Bluetooth dongle for the controller.

---

## 6. Controls in Big Picture — do not start with Decky

**Decky Loader on Ubuntu is unsupported and apparently unreported.** The
maintainer's position is that it "works on most modern Linux distros but is not
tested against them", only against SteamOS. [MAINTAINER] Its installer has no
hard SteamOS path, but:

- Decky 3.3.x **fails to initialise on non-SteamOS Arch** while 3.2.10 works —
  open, unresolved (#1008, 2026-10-29). [FORUM]
- In *desktop* Big Picture it works on **first launch only**; closing and
  reopening Big Picture breaks it without a Steam restart. [FORUM]
- Its service runs **as root**, needs Steam's CEF remote debugging enabled, and
  occupies ports 8080 and 1337. [OFFICIAL]

**Prior art warning, directly on point:** `stensmir/xg-mobile-linux` is the
closest project to this goal (XG Mobile + Decky). It is SteamOS-only, and it
reports Game Mode **external output over the eGPU as "still unresolved"**, plus a
black screen on the first Decky/Big-Picture transition on an external 4K display.
[OFFICIAL, that project's own docs] `Kentronix57/Decky-Loader-XGMobile-Manager`
targets SteamOS/Bazzite/CachyOS, writes ASUS WMI directly, is self-disclosed
AI-assisted and tested on one Ally. Reference material, not a recipe.

### Ranked

| Option | Effort | Robustness | Note |
|---|---|---|---|
| `ally-platform` CLI + socket as the one source of truth | done | high | Everything below is a thin client of it. |
| **`zenity`/`yad` list dialog as a non-Steam shortcut** | low | med-high | **Start here.** ~50 lines of shell. Needs `GDK_BACKEND=x11` and a keyboard-style Steam Input layout. |
| Small SDL2/GTK4 gamepad-native app | medium | high | No dependence on Valve internals. May need Steam Input disabled per-shortcut. |
| Decky plugin relaying to the socket | medium | **low on Ubuntu** | Best UX (reachable inside games, in the QAM) and the worst platform risk. |
| Terminal/TUI shortcut | low | **low** | gamescope is **Xwayland-only** by default; `--expose-wayland` has broken modifier keys (#1740). An X11 terminal beats `foot`, which is Wayland-only. |

---

## 7. Traps specific to this machine

### 7.1 `HDMI-A-1` is the only safe EDID / dummy-plug target

`drm.edid_firmware` takes **connector names with no card field**, and matches by
prefix `strncmp`. [SRC] Combined with FINDINGS §21 (connector names move across
reboots), on this host:

```
HDMI-A-1   eGPU   <- unique to the eGPU, and unchanged across the reboot
DP-9       eGPU   <- was DP-1 before the reboot
DP-1..DP-8 iGPU   <- DP-1 is now an iGPU connector
```

So `drm.edid_firmware=DP-1:…` would inject onto the **iGPU**. Only `HDMI-A-1` is
both unique to the eGPU and stable. The same applies to
`gamescope --prefer-output`: resolve it at launch from the PCI address, never
bake the string into a unit file.

### 7.2 Kernel 7.0 removed the built-in EDID blobs

Kernel 6.8 shipped `edid/1920x1080.bin` and friends inside the kernel; **7.0 does
not** — `drm_edid_load.c` only calls `request_firmware()`. [SRC, both versions]
`CONFIG_DRM_LOAD_EDID_FIRMWARE=y` here and the parameter is runtime-writable, but
`/lib/firmware/edid/` does not exist and no apt package provides blobs. One must
be generated or copied from a real monitor. `edid-decode`,
`libdisplay-info-bin` and `read-edid` are all in the repos.

The blob likely needs to be in the **initramfs**, since `amdgpu` is a module and
the firmware request happens at connector probe. The exact Ubuntu hook is
**UNCONFIRMED**.

### 7.3 Sunshine needs near-root capability

Its postinst runs `setcap cap_sys_admin,cap_sys_nice+p /usr/bin/sunshine`.
`CAP_SYS_ADMIN` is effectively root for that binary, and KMS capture does not
work without it. Flagged deliberately: it is a broad capability on a
network-listening service. [BINARY, 26.04 postinst]

A `sunshine_…+ubuntu26.04_amd64.deb` exists in release `2026.1202.2141`
(published **today**), which removes the "not in the repos" blocker. Installing
the `.deb` directly avoids adding a third-party apt source. The AppImage and
Flatpak builds **cannot** do KMS capture. [OFFICIAL]

### 7.4 gamescope needs `CAP_SYS_NICE`, and Ubuntu does not set it

The package ships no `setcap`. Without it gamescope logs "No CAP_SYS_NICE,
falling back to regular-priority". `setcap 'CAP_SYS_NICE=eip' /usr/games/gamescope`
is the fix; it must be redone after every package update and is reported to break
the Steam in-game overlay. [FORUM]

Also: the gamescope WSI layer in the Ubuntu package is **x86_64 only** — there is
no i386 variant, so 32-bit games would run without it. [BINARY]

---

## 8. Open questions that need a TEST, not a search

Nobody has published an answer to these for this combination
(Ubuntu 26.04 / kernel 7.0 / AMD / eGPU / headless):

1. Does gamescope's DRM backend drive an **EDID-injected or dummy-plugged
   `HDMI-A-1` on the eGPU**? The one adjacent report is NVIDIA, where the mode
   was read but the atomic flip failed — not evidence either way for amdgpu.
2. Does **Sunshine KMS capture** pick up that session, and does it select the
   right output? Wrong-output selection is a documented trap.
3. Can gamescope run Steam with **zero connected connectors**? The source falls
   back to a mode-less "Virtual screen" and does not exit; no report exists of
   whether Steam is usable in that state.
4. Does **xpadneo v0.10.5 build on kernel 7.0**?
5. Does the MT7922 handle a controller **and** A2DP headphones without stutter —
   and what band is the WiFi on?
6. Do `zenity`/`yad` render and take input inside a gamescope session?
7. Does Decky 3.3.x initialise on Ubuntu 26.04 with a native Steam `.deb`?
   (Test on a throwaway user.)

Question 1 is the gate: if it fails, the whole architecture in §1 fails with it,
and the fallback is rendering on the **iGPU** to the internal panel — which
abandons the eGPU for gaming.

---

## 9. Sources and method

Four parallel research passes, each instructed to honour `robots.txt` and to
grade its evidence. Hosts that refuse automated fetches were skipped rather than
worked around: `wiki.archlinux.org` (Anubis), `wiki.gentoo.org`,
`gitlab.freedesktop.org` and `git.kernel.org` (all disallow AI agents). Arch
wiki material below therefore comes from search snippets only and is marked.

Primary sources read: gamescope 3.16.20 source and `--help`; Ubuntu's gamescope,
wayvnc, Sunshine, `libspa-0.2-bluetooth` and wireplumber packages inspected
without installing; Linux v7.0 `hid-microsoft.c`, `xpad.c`, `l2cap_core.c`,
`drm_edid_load.c` (and v6.8 for comparison); ChimeraOS `gamescope-session`;
Decky Loader installer, service unit and Linux platform backend; xpadneo docs;
Bazzite and LizardByte docs. Local facts were read from this host directly.

Grades: `[SRC]` source read, `[OFFICIAL]` vendor docs/package, `[BINARY]` package
inspected here, `[FORUM]` issue or forum report, `[INFER]` deduction,
`[UNCONFIRMED]` not established.
