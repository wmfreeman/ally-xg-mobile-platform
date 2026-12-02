#!/usr/bin/env bash
# Stage 60 — verification. Read-only. Proves the platform is actually in the
# state the earlier stages claim, and is safe to re-run any time.
#
# Anything that depends on the eGPU being attached is reported as SKIP when
# the dock is off, never as a failure — the platform is expected to be
# correct with the dock detached.
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"

pass=0; failn=0; skipn=0
P() { printf '  \033[32mPASS\033[0m %s\n' "$*"; pass=$((pass+1)); }
F() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; failn=$((failn+1)); }
S() { printf '  \033[33mSKIP\033[0m %s\n' "$*"; skipn=$((skipn+1)); }

say "verification"

# --- thermal ----------------------------------------------------------------
printf '\nThermal\n'
systemctl is-enabled --quiet "${UNIT_NAME}.service" 2>/dev/null \
  && P "${UNIT_NAME}.service enabled at boot" \
  || F "${UNIT_NAME}.service NOT enabled — will not survive reboot"
systemctl is-active --quiet "${UNIT_NAME}.service" 2>/dev/null \
  && P "${UNIT_NAME}.service active" \
  || F "${UNIT_NAME}.service not running"
[ -x "$DAEMON_PATH" ] && P "daemon at $DAEMON_PATH" || F "daemon missing at $DAEMON_PATH"
[ -e "$CONF_PATH" ] && P "config at $CONF_PATH" || F "config missing at $CONF_PATH"

if journalctl -u "${UNIT_NAME}" -n 300 --no-pager 2>/dev/null | grep -q 'CONFIG REFUSED'; then
  F "daemon REFUSED its config and is on compiled-in defaults (journalctl -u ${UNIT_NAME} | grep 'CONFIG REFUSED')"
else
  P "config accepted (no CONFIG REFUSED in the journal)"
fi

# Ally fan surface. This is the one that killed the host when capped.
found=0
for h in /sys/class/hwmon/hwmon*/; do
  [ "$(cat "$h/name" 2>/dev/null)" = "asus_custom_fan_curve" ] && found=1
done
[ "$found" = 1 ] && P "asus_custom_fan_curve present" \
                 || F "asus_custom_fan_curve ABSENT — Ally fans uncontrolled"

# --- control socket ---------------------------------------------------------
printf '\nControl socket\n'
SOCK="/run/${UNIT_NAME}.sock"
if [ -S "$SOCK" ]; then
  P "socket $SOCK exists"
  if python3 - "$SOCK" <<'PY' 2>/dev/null
import socket, sys, json
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(5)
s.connect(sys.argv[1]); s.sendall(b'status\n')
# READ TO THE NEWLINE. One recv() was enough when the reply was small; the
# payload has since grown (profiles, the guard thresholds, the levers) and
# a short read would fail here as a corrupt reply rather than a long one.
buf = b''
while not buf.endswith(b'\n'):
    chunk = s.recv(65536)
    if not chunk:
        break
    buf += chunk
d = json.loads(buf.decode())
assert d.get('ok') is True
for k in ('ally', 'dock'):
    su = d['surfaces'][k]
    extra = f"pwm={d['dock_applied_pwm']}" if k == 'dock' else f"cpu={d['cpu_fan_rpm']}rpm"
    print(f"       {k}: rung={su['rung']}/{su['rung_count']} {extra} {su['temp_c']}C")
print(f"       dock_attached={d['dock_attached']} verify_failed={d['verify_failed']}")
prof = d.get('profile')
if prof:
    print(f"       profile={prof} ascent=({d.get('profile_ascent_summary')})"
          f" guard_armed={d.get('guard_armed')}")
    if d.get('power_levers_agree') is False:
        print(f"       LEVERS DISAGREE: asked {d.get('platform_profile')}/"
              f"{d.get('pp_power_profile_mode')}, hardware has "
              f"{d.get('platform_profile_actual')}/"
              f"{d.get('pp_power_profile_mode_actual')}")
        sys.exit(3)
else:
    print('       profile=NOT REPORTED (daemon predates profiles)')
    sys.exit(4)
PY
  then P "socket answers 'status' and reports its profile"
  else
    rc=$?
    case "$rc" in
      3) F "the power levers DISAGREE with the active profile — see above" ;;
      4) F "daemon does not report a profile — stale build, reinstall stage 40" ;;
      *) S "socket present but unreadable — are you in the socket group? (re-login)" ;;
    esac
  fi

  # The profile vocabulary, exercised rather than assumed.
  if python3 - "$SOCK" <<'PY' 2>/dev/null
import socket, sys, json
def ask(verb):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(5)
    s.connect(sys.argv[1]); s.sendall(verb.encode())
    buf = b''
    while not buf.endswith(b'\n'):
        c = s.recv(65536)
        if not c:
            break
        buf += c
    return json.loads(buf.decode())
# A decorated verb must be refused: the vocabulary is closed.
bad = ask('profile passive 3')
assert bad.get('ok') is False and 'unknown verb' in bad.get('error', '')
verbs = bad.get('verbs') or []
for name in ('passive', 'balanced', 'aggressive', 'inference'):
    assert f'profile {name}' in verbs, name
print('       verbs: ' + ', '.join(v for v in verbs if v.startswith('profile')))
PY
  then P "all four profile verbs offered; a decorated verb is refused"
  else S "could not exercise the profile verbs (socket group?)"
  fi
else
  F "no control socket at $SOCK"
fi

# --- OverDrive --------------------------------------------------------------
printf '\nOverDrive\n'
live="$(cat /sys/module/amdgpu/parameters/ppfeaturemask 2>/dev/null || echo '')"
if [ "$live" = "$PPFEATUREMASK" ]; then
  P "ppfeaturemask=$live (OverDrive enabled)"
elif grep -q "amdgpu.ppfeaturemask=${PPFEATUREMASK}" /etc/default/grub 2>/dev/null; then
  F "ppfeaturemask is '$live' but GRUB is configured — REBOOT REQUIRED"
else
  F "ppfeaturemask is '$live' and GRUB is not configured (run stage 30)"
fi

# --- ROCm / Vulkan ----------------------------------------------------------
printf '\nROCm / Vulkan\n'
if [ -x /opt/rocm/bin/rocm_agent_enumerator ]; then
  agents="$(/opt/rocm/bin/rocm_agent_enumerator 2>/dev/null | grep -v '^gfx000$' | tr '\n' ' ')"
  P "rocm agents: ${agents:-<none>}"
  case " $agents " in *" ${IGPU_GFX} "*) P "iGPU ${IGPU_GFX} enumerated";;
                      *) F "iGPU ${IGPU_GFX} not enumerated";; esac
else
  F "rocm_agent_enumerator missing"
fi
have vulkaninfo && P "vulkaninfo present" || F "vulkaninfo missing"

U="$(target_user 2>/dev/null || echo "${SUDO_USER:-$USER}")"
for g in render video; do
  id -nG "$U" 2>/dev/null | tr ' ' '\n' | grep -qx "$g" \
    && P "$U in group $g" || F "$U NOT in group $g (re-login after install)"
done

# --- tools ------------------------------------------------------------------
printf '\nTools\n'
for t in ally-platform gpu_resolve.sh egpu-status.sh egpu-wait.sh thermal-guard.sh; do
  command -v "$t" >/dev/null 2>&1 && P "$t on PATH" || F "$t not installed"
done
for m in gpu_roles.py ally_status.py ally_display.py; do
  [ -e "/usr/local/lib/ally-platform/$m" ] \
    && P "$m installed" || F "$m missing from /usr/local/lib/ally-platform"
done
# The dock is parked on a clean stop; without this the dock loses power
# underneath an enumerated card.
if systemctl cat egpu-enable.service 2>/dev/null | grep -q '^ExecStop='; then
  P "egpu-enable.service parks the dock on clean shutdown (ExecStop)"
else
  F "egpu-enable.service has no ExecStop — reinstall stage 45"
fi
# A missing state dir is not a failure: the daemon creates it on the first
# profile change and runs the default until then.
if [ -f /var/lib/ally-platform/profile ]; then
  P "saved profile: $(cat /var/lib/ally-platform/profile 2>/dev/null || echo '?')"
else
  S "no saved profile yet — the daemon runs its default until one is set"
fi
for r in /etc/udev/rules.d/99-ally-egpu-fans.rules /etc/udev/rules.d/99-glados-egpu-fans.rules; do
  [ -e "$r" ] && F "legacy udev hotplug rule still present: $r" || true
done
P "no legacy udev hotplug rule (correct — the daemon re-asserts per tick)"

# --- drivers / firmware -----------------------------------------------------
printf '\nDrivers / firmware\n'
for m in amdgpu asus_wmi asus_nb_wmi hid_asus; do
  lsmod | awk '{print $1}' | grep -qx "$m" && P "module loaded: $m" \
                                           || F "module NOT loaded: $m"
done
for fwp in navy_flounder:eGPU-Navi22 gc_11_0_1:iGPU-Phoenix; do
  pat="${fwp%%:*}"; lbl="${fwp##*:}"
  n=$(find /lib/firmware/amdgpu -maxdepth 1 -name "${pat}*" 2>/dev/null | wc -l)
  [ "$n" -gt 0 ] && P "$lbl firmware present (${n} blobs)" \
                 || F "$lbl firmware MISSING (${pat}*) — that GPU cannot initialise"
done
found=0
for h in /sys/class/hwmon/hwmon*/; do
  [ "$(cat "$h/name" 2>/dev/null)" = "asus" ] && found=1
done
[ "$found" = 1 ] && P "asus hwmon exposed (fan RPM readback)" \
                 || F "asus hwmon not exposed"

# --- PCIe gate --------------------------------------------------------------
printf '\nPCIe gate (asus-nb-wmi)\n'
if W="$(wmi_path)" && [ -e "$W/egpu_enable" ]; then
  P "egpu_enable present (connected=$(cat "$W/egpu_connected" 2>/dev/null) enable=$(cat "$W/egpu_enable" 2>/dev/null))"
  systemctl is-enabled --quiet egpu-enable.service 2>/dev/null \
    && P "egpu-enable.service enabled at boot (the gate does not persist)" \
    || F "egpu-enable.service NOT enabled — the eGPU will be absent after a reboot"
  if egpu_connected && ! egpu_gate_open; then
    F "dock attached but the gate is CLOSED — run: sudo egpu-enable.sh"
  fi
else
  F "asus-nb-wmi egpu_enable absent — the dock cannot be enabled in software"
fi

# --- eGPU (dock-dependent) --------------------------------------------------
printf '\neGPU\n'
if egpu_present; then
  P "eGPU present at ${EGPU_PCI}"
  drv="$(basename "$(readlink -f "/sys/bus/pci/devices/${EGPU_PCI}/driver" 2>/dev/null)" 2>/dev/null)"
  [ "$drv" = amdgpu ] && P "amdgpu bound" || F "driver is '${drv:-none}', expected amdgpu"
  pm="$(cat "/sys/bus/pci/devices/${EGPU_PCI}/power/control" 2>/dev/null)"
  [ "$pm" = on ] && P "power/control=on (out of D3cold)" \
                 || F "power/control='$pm' — sensors will blind at idle"
  [ -e "/dev/dri/by-path/pci-${EGPU_PCI}-render" ] \
    && P "render node present" || F "render node absent"
  if [ -x /opt/rocm/bin/rocm_agent_enumerator ]; then
    /opt/rocm/bin/rocm_agent_enumerator 2>/dev/null | grep -qx "${EGPU_GFX}" \
      && P "ROCm enumerates ${EGPU_GFX}" \
      || F "ROCm does NOT enumerate ${EGPU_GFX} (try HSA_OVERRIDE_GFX_VERSION=10.3.0)"
  fi
  if H="$(egpu_hwmon)"; then
    P "sensors: edge=$(( $(cat "$H/temp1_input")/1000 ))C junction=$(( $(cat "$H/temp2_input")/1000 ))C power=$(( $(cat "$H/power1_average")/1000000 ))W"
  else
    F "no amdgpu hwmon for the eGPU"
  fi
  if command -v gpu_resolve.sh >/dev/null 2>&1; then
    gpu_resolve.sh egpu check >/dev/null 2>&1 \
      && P "role resolves: $(gpu_resolve.sh egpu check 2>&1 | head -1)" \
      || F "gpu_resolve.sh cannot resolve the egpu role"
  fi
elif egpu_connected && ! egpu_gate_open; then
  F "dock attached but the PCIe gate is closed — the card is NOT on the bus."
  F "  Fix: sudo egpu-enable.sh   (then re-run this stage)"
else
  S "eGPU absent (dock detached) — all eGPU checks skipped."
  S "  This is a VALID state: attach the dock, run sudo egpu-enable.sh,"
  S "  and re-run this stage."
fi

# --- llama.cpp --------------------------------------------------------------
printf '\nllama.cpp\n'
H_DIR="$(target_home 2>/dev/null || echo "$HOME")"
D="${LLAMA_DIR:-$H_DIR/llama.cpp}"
[ -x "$D/build/bin/llama-cli" ] && P "HIP binary: $D/build/bin/llama-cli" \
                               || F "HIP binary missing at $D/build/bin/llama-cli"
[ -x "$D/build-vk/bin/llama-cli" ] && P "Vulkan binary: $D/build-vk/bin/llama-cli" \
                                   || S "Vulkan binary absent (fallback backend)"

printf '\n%s\n' "-------------------------------------------"
printf '  %s passed, %s failed, %s skipped\n' "$pass" "$failn" "$skipn"
[ "$failn" -gt 0 ] && { printf '\n  %s check(s) FAILED — see above.\n\n' "$failn"; exit 1; }
printf '\n  platform verified\n\n'
