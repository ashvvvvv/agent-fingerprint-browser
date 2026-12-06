#!/bin/sh
set -e
: "${FP_SEED:=10042001}"
: "${FP_PLATFORM:=windows}"
: "${FP_LANG:=en-US}"
: "${FP_TIMEZONE:=UTC}"
: "${FP_BROWSER_ENGINE:=apostate-chromium}"
: "${FP_BROWSER_USER:=fpbrowser}"
export FP_BROWSER_ENGINE FP_BROWSER_USER
: "${RDP_USER:=admin}"
: "${ENABLE_NOVNC:=true}"
: "${VNC_PASSWORD:=${VNC_PW:-}}"
: "${RDP_PASSWORD:=${VNC_PASSWORD:-}}"
: "${CDP_TOKEN:=}"
: "${SCREEN_SIZE:=1920,1080}"
export SCREEN_SIZE
: "${GL_BACKEND:=gl}"
: "${TLS_CN:=fp-browser.local}"
: "${FP_ASSETS_DIR:=/opt/fp-assets}"

NOVNC_ENABLED=1
case "$(printf '%s' "$ENABLE_NOVNC" | tr '[:upper:]' '[:lower:]')" in
  false|0|no|off)
    NOVNC_ENABLED=0
    ;;
esac

if [ -z "$CDP_TOKEN" ] || [ "$CDP_TOKEN" = "local" ]; then
  echo "ERROR: CDP_TOKEN not set" >&2
  exit 1
fi
unset CDP_TOKEN

if [ "$NOVNC_ENABLED" = "1" ]; then
  if [ -z "$VNC_PASSWORD" ]; then
    echo "ERROR: VNC_PASSWORD (or VNC_PW) must be set when ENABLE_NOVNC is enabled" >&2
    exit 1
  fi
  VNCPASS_BIN="$(command -v tigervncpasswd || command -v vncpasswd || true)"
  if [ -z "$VNCPASS_BIN" ]; then
    echo "ERROR: tigervncpasswd (or vncpasswd) binary not found; refusing to start VNC" >&2
    exit 1
  fi
fi

if [ -z "$RDP_PASSWORD" ]; then
  echo "ERROR: RDP_PASSWORD (or VNC_PASSWORD) not set" >&2
  exit 1
fi

SCREEN_W=$(echo "$SCREEN_SIZE" | cut -d',' -f1)
SCREEN_H=$(echo "$SCREEN_SIZE" | cut -d',' -f2)

# Clean all stale locks, sockets & PID files across container restarts
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 /tmp/.vncpasswd /run/fp-vnc.secret /run/dbus/pid /run/dbus/system_bus_socket
rm -f /run/xrdp*.pid /var/run/xrdp*.pid /run/xrdp/*.pid /var/run/xrdp/*.pid
rm -rf /run/xrdp/sockdir
rm -f /profile/SingletonLock /profile/SingletonCookie /profile/SingletonSocket /tmp/fp-panel-profile/Singleton*
find /profile/_fp_manager/envs -maxdepth 2 -name 'Singleton*' -delete 2>/dev/null || true
mkdir -p /run/xrdp/sockdir/0 /run/dbus /tmp/runtime-root /tmp/.X11-unix /profile/_fp_manager/envs
chmod 1777 /run/xrdp /run/xrdp/sockdir /run/xrdp/sockdir/0 /tmp/.X11-unix
chmod 700 /tmp/runtime-root
export XDG_RUNTIME_DIR=/tmp/runtime-root
export LP_NUM_THREADS=4

# Ensure dedicated non-root user for workspace Chromium processes (enables WebGPU & UID isolation from root secrets)
if [ -n "$FP_BROWSER_USER" ] && [ "$FP_BROWSER_USER" != "root" ]; then
  if ! id "$FP_BROWSER_USER" >/dev/null 2>&1; then
    useradd -m -s /bin/sh "$FP_BROWSER_USER"
  fi
  mkdir -p "/tmp/runtime-${FP_BROWSER_USER}"
  chown "${FP_BROWSER_USER}:${FP_BROWSER_USER}" "/tmp/runtime-${FP_BROWSER_USER}"
  chmod 700 "/tmp/runtime-${FP_BROWSER_USER}"
  # Grant workspace ownership to non-root browser user while keeping manager state (profiles.json) root-only 0600
  chown "${FP_BROWSER_USER}:${FP_BROWSER_USER}" /profile 2>/dev/null || true
  for item in /profile/*; do
    [ -e "$item" ] || continue
    base=$(basename "$item")
    case "$base" in
      _fp_manager|_fp_fonts) ;;
      *) chown -R "${FP_BROWSER_USER}:${FP_BROWSER_USER}" "$item" 2>/dev/null || true ;;
    esac
  done
  chown "root:${FP_BROWSER_USER}" /profile/_fp_manager /profile/_fp_manager/envs 2>/dev/null || true
  chmod 750 /profile/_fp_manager /profile/_fp_manager/envs 2>/dev/null || true
  if [ -f /profile/_fp_manager/profiles.json ]; then
    chown root:root /profile/_fp_manager/profiles.json 2>/dev/null || true
    chmod 600 /profile/_fp_manager/profiles.json 2>/dev/null || true
  fi
  for envdir in /profile/_fp_manager/envs/*; do
    [ -d "$envdir" ] || continue
    chown -R "${FP_BROWSER_USER}:${FP_BROWSER_USER}" "$envdir" 2>/dev/null || true
  done
fi

# Auto-register optional user-mounted Windows/macOS fonts from /profile/_fp_fonts (no Docker rebuild required)
if [ -d /profile/_fp_fonts ] && [ -n "$(ls -A /profile/_fp_fonts 2>/dev/null)" ]; then
  mkdir -p /usr/local/share/fonts
  ln -sfn /profile/_fp_fonts /usr/local/share/fonts/fp-custom
  chmod -R a+rX /profile/_fp_fonts 2>/dev/null || true
  fc-cache -f >/dev/null 2>&1 || true
fi

# Initialize internal service token & curl header config (0600 root:root, never exposed in ps aux or to browser user)
if [ -z "${MANAGER_INTERNAL_TOKEN:-}" ]; then
  MANAGER_INTERNAL_TOKEN="$(openssl rand -hex 32)"
fi
export MANAGER_INTERNAL_TOKEN
rm -f /run/fp-internal.token /run/fp-curl-internal.cfg
(
  umask 077
  printf '%s\n' "$MANAGER_INTERNAL_TOKEN" > /run/fp-internal.token
  ESCAPED_INTERNAL_TOKEN=$(printf '%s' "$MANAGER_INTERNAL_TOKEN" | sed 's/\\/\\\\/g; s/"/\\"/g')
  printf 'header = "X-Internal-Token: %s"\n' "$ESCAPED_INTERNAL_TOKEN" > /run/fp-curl-internal.cfg
)
chmod 600 /run/fp-internal.token /run/fp-curl-internal.cfg

# Null ALSA device prevents headless audio polling overhead & error spam (0 MB RAM)
cat << 'ALSAEOF' > /etc/asound.conf
pcm.!default {
  type null
}
ctl.!default {
  type null
}
ALSAEOF

# Chromium managed isolation policy: block file://, loopback, internal services & container/gateway IPs except :9300
mkdir -p /etc/chromium/policies/managed
cat << 'POLICYEOF' > /etc/chromium/policies/managed/fp-isolation.json
{
  "URLBlocklist": ["file://*", "filesystem://*", "127.0.0.1", "localhost", "[::1]", "0.0.0.0", "[::]", "[::ffff:0:0]", "[::ffff:0.0.0.0]", "[::ffff:7f00:1]", "[::ffff:127.0.0.1]", "fp-browser", "fp-gateway", "fp-net", "*:9224", "*:9300"],
  "URLAllowlist": ["http://127.0.0.1:9300"]
}
POLICYEOF
RUNTIME_IPS="$(hostname -I 2>/dev/null || true)" python3 - << 'PYEOF' 2>/dev/null || true
import contextlib, ipaddress, json, os, pathlib, socket, struct
p, raw, extra = pathlib.Path("/etc/chromium/policies/managed/fp-isolation.json"), os.environ.get("RUNTIME_IPS", "").split(), [f"*:{port}" for port in range(19201, 19300)]
_skip = lambda a: (b := (a.ipv4_mapped if a.version == 6 and a.ipv4_mapped else a)).is_loopback or b.is_unspecified or b.is_multicast or b.is_reserved
_ok_host = lambda s: bool(s) and all(ch.isalnum() or ch in ".-_" for ch in s)
for h in (socket.gethostname(), "fp-browser", "fp-gateway"):
    with contextlib.suppress(Exception): raw += [ai[4][0] for ai in socket.getaddrinfo(h, None)]
with contextlib.suppress(Exception):
    for c in (r.split() for r in pathlib.Path("/proc/net/route").read_text("utf-8", "ignore").splitlines()[1:]):
        if len(c) >= 3 and c[1] == "00000000" and c[2] != "00000000" and len(c[2]) == 8:
            with contextlib.suppress(ValueError): raw.append(socket.inet_ntoa(struct.pack("=I", int(c[2], 16))))
with contextlib.suppress(Exception):
    for c in (r.split("#", 1)[0].split(";", 1)[0].split() for r in pathlib.Path("/etc/resolv.conf").read_text("utf-8", "ignore").splitlines()):
        if len(c) >= 2 and c[0].lower() in ("search", "domain"):
            extra += [f"{s}.{d}" for x in c[1:] if _ok_host(d := x.strip(".").lower()) for s in ("fp-browser", "fp-gateway")]
with contextlib.suppress(Exception):
    for c in (r.split("#", 1)[0].split() for r in pathlib.Path("/etc/hosts").read_text("utf-8", "ignore").splitlines()):
        with contextlib.suppress(ValueError):
            if len(c) >= 2 and not _skip(ipaddress.ip_address(c[0].split("%", 1)[0].strip("[]"))):
                raw.append(c[0]); extra += [a for x in c[1:] if _ok_host(a := x.strip(".").lower())]
bl = (d := json.loads(p.read_text("utf-8"))).setdefault("URLBlocklist", []); before = len(bl)
for tok in raw:
    with contextlib.suppress(ValueError):
        if not _skip(ip := ipaddress.ip_address(tok.split("%", 1)[0].strip("[]"))):
            v4 = ip.ipv4_mapped if ip.version == 6 else (ip if ip.version == 4 else None)
            extra += [v4.compressed, f"[{ipaddress.IPv6Address(int(v4) | 0xFFFF00000000).compressed}]", f"[::ffff:{v4.compressed}]"] if v4 else [f"[{ip.compressed}]"]
bl.extend(dict.fromkeys(e for e in extra if e and e not in bl))
if len(bl) > before:
    t = p.with_suffix(".json.tmp"); t.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8"); os.replace(t, p)
PYEOF
chmod 644 /etc/chromium/policies/managed/fp-isolation.json

# Ensure system D-Bus config exists so Chromium/GLib never spam /run/dbus/system_bus_socket errors
if [ ! -f /usr/share/dbus-1/system.conf ]; then
  mkdir -p /usr/share/dbus-1
  cat << 'DBUSEOF' > /usr/share/dbus-1/system.conf
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>system</type>
  <listen>unix:path=/run/dbus/system_bus_socket</listen>
  <standard_system_servicedirs/>
  <policy context="default">
    <allow send_destination="*"/>
    <allow receive_sender="*"/>
    <allow own="*"/>
    <allow user="*"/>
  </policy>
</busconfig>
DBUSEOF
fi

# Start system & session D-Bus cleanly (scrub all secrets from daemon environments)
env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW \
  dbus-daemon --system --fork >/dev/null 2>&1 || true
eval "$(env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW dbus-launch --sh-syntax)" >/dev/null 2>&1 || true

# Helper to launch or focus the built-in multi-workspace console inside Xorg :99
cat << 'PANELEOF' > /usr/local/bin/open-fp-panel
#!/bin/sh
export DISPLAY="${DISPLAY:-:99}"
WID=$(xdotool search --onlyvisible --class "fp-manager-ui" 2>/dev/null | tail -n 1)
if [ -n "$WID" ]; then
  xdotool windowraise "$WID" >/dev/null 2>&1 || true
  xdotool windowactivate --sync "$WID" >/dev/null 2>&1 || true
  exit 0
fi
TICKET=$(curl -sf --max-time 2 -X POST -K /run/fp-curl-internal.cfg http://127.0.0.1:9300/api/internal/desktop-ticket 2>/dev/null || true)
if [ -n "$TICKET" ]; then
  case "$TICKET" in
    *'"ticket"'*)
      TICKET=$(printf '%s' "$TICKET" | tr -d '\r\n' | sed -n 's/.*"ticket"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
      ;;
    *)
      TICKET=$(printf '%s' "$TICKET" | tr -d ' \t\r\n"')
      ;;
  esac
  case "$TICKET" in
    ''|*[!A-Za-z0-9._~-]*)
      TICKET=""
      ;;
  esac
fi
PANEL_URL="http://127.0.0.1:9300/"
if [ -n "$TICKET" ]; then
  PANEL_URL="http://127.0.0.1:9300/auth/desktop-bootstrap?ticket=${TICKET}"
fi
unset ADMIN_PASSWORD ADMIN_PW MANAGER_INTERNAL_TOKEN CDP_TOKEN VNC_PASSWORD VNC_PW RDP_PASSWORD RDP_PW
GOOGLE_API_KEY=no GOOGLE_DEFAULT_CLIENT_ID=no GOOGLE_DEFAULT_CLIENT_SECRET=no \
nohup /opt/fp-chromium/chrome \
  --no-sandbox \
  --test-type \
  --hide-crash-restore-bubble \
  --window-size=1260,800 \
  --class=fp-manager-ui \
  --user-data-dir=/tmp/fp-panel-profile \
  --no-first-run \
  --no-default-browser-check \
  --enable-unsafe-swiftshader \
  --use-gl=angle \
  --use-angle=__GL_BACKEND__ \
  --ignore-gpu-blocklist \
  --app="$PANEL_URL" >/tmp/fp-panel-ui.log 2>&1 </dev/null &
PANELEOF
sed -i "s|__GL_BACKEND__|${GL_BACKEND}|g" /usr/local/bin/open-fp-panel
chmod +x /usr/local/bin/open-fp-panel

# Ensure Linux user for RDP PAM authentication and map its chansrv UID dir to root's :99 chansrv socket dir
if ! id "$RDP_USER" >/dev/null 2>&1; then
  useradd -m -s /bin/sh "$RDP_USER"
fi
printf '%s:%s\n' "$RDP_USER" "$RDP_PASSWORD" | chpasswd
unset RDP_PASSWORD RDP_PW
RDP_UID=$(id -u "$RDP_USER")
if [ "$RDP_UID" != "0" ] && [ ! -e "/run/xrdp/sockdir/${RDP_UID}" ]; then
  ln -s /run/xrdp/sockdir/0 "/run/xrdp/sockdir/${RDP_UID}"
fi

# Generate persistent self-signed TLS cert inside /etc/xrdp if absent
if [ ! -f /etc/xrdp/cert.pem ] || [ ! -f /etc/xrdp/key.pem ]; then
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout /etc/xrdp/key.pem -out /etc/xrdp/cert.pem \
    -days 3650 -subj "/CN=${TLS_CN}" >/dev/null 2>&1
  chmod 600 /etc/xrdp/key.pem
  chmod 644 /etc/xrdp/cert.pem
fi

# Apply modular xrdp, Openbox, tint2, and noVNC static assets
ln -sf /etc/xrdp/km-00000409.ini /etc/xrdp/km-00000804.ini
cp "${FP_ASSETS_DIR}/desktop/xrdp_gfx.toml" /etc/xrdp/gfx.toml
cp "${FP_ASSETS_DIR}/desktop/xrdp.ini" /etc/xrdp/xrdp.ini

if [ -d /usr/share/novnc ] && [ -d "${FP_ASSETS_DIR}/novnc" ]; then
  for asset in fp-favicon.svg index.html defaults.json fp-ui.css fp-sso.js; do
    cp "${FP_ASSETS_DIR}/novnc/${asset}" "/usr/share/novnc/${asset}"
    chmod 644 "/usr/share/novnc/${asset}"
  done
  if [ -f /usr/share/novnc/vnc.html ]; then
    python3 "${FP_ASSETS_DIR}/novnc/patch_vnc_html.py" /usr/share/novnc/vnc.html
  fi
fi

mkdir -p /root/.config/openbox /root/.config/tint2 /usr/share/themes/MinimalLight/openbox-3
cp "${FP_ASSETS_DIR}/desktop/openbox_themerc" /usr/share/themes/MinimalLight/openbox-3/themerc
cp "${FP_ASSETS_DIR}/desktop/openbox_menu.xml" /root/.config/openbox/menu.xml
cp "${FP_ASSETS_DIR}/desktop/openbox_rc.xml" /root/.config/openbox/rc.xml
cp "${FP_ASSETS_DIR}/desktop/tint2rc" /root/.config/tint2/tint2rc

# 1. Start persistent standalone Xorg + xorgxrdp on :99 (24-bit color preserved, dynamic resize enabled)
env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW \
  XRDP_START_WIDTH="$SCREEN_W" XRDP_START_HEIGHT="$SCREEN_H" XRDP_SOCKET_PATH=/run/xrdp/sockdir \
  /usr/lib/xorg/Xorg :99 -config xrdp/xorg.conf -noreset -nolisten tcp -dpi 96 -dpms -s 0 -logfile /tmp/xorg.log >/tmp/xorg.out 2>&1 &
XORG_PID=$!

i=0
while [ ! -S /run/xrdp/sockdir/xrdp_display_99 ] && [ $i -lt 40 ]; do sleep 0.25; i=$((i+1)); done
kill -0 $XORG_PID 2>/dev/null || { echo "Xorg failed"; cat /tmp/xorg.log; exit 1; }

export DISPLAY=:99
xset s off -dpms 2>/dev/null || true
if [ -n "$FP_BROWSER_USER" ] && [ "$FP_BROWSER_USER" != "root" ]; then
  xhost "+SI:localuser:${FP_BROWSER_USER}" >/dev/null 2>&1 || true
fi
env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW openbox >/tmp/openbox.log 2>&1 &
env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW tint2 -c /root/.config/tint2/tint2rc >/tmp/tint2.log 2>&1 &

# 2. Start xrdp + xrdp-sesman + xrdp-chansrv (Native H.264 EGFX RDP on 3389 + 0ms clipboard)
env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW DISPLAY=:99 XRDP_SOCKET_PATH=/run/xrdp/sockdir /usr/sbin/xrdp-chansrv >/tmp/chansrv.log 2>&1 &
sleep 0.3
chmod -R 777 /run/xrdp/sockdir 2>/dev/null || true
env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW /usr/sbin/xrdp-sesman >/tmp/sesman.log 2>&1
env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW /usr/sbin/xrdp >/tmp/xrdp-daemon.log 2>&1

# 3. Start Web channel (X0tigervnc + noVNC on 6080, 15fps cap, VncAuth fail-closed)
rm -f /tmp/.vncpasswd /run/fp-vnc.secret
if [ "$NOVNC_ENABLED" = "1" ]; then
  if [ -z "$VNC_PASSWORD" ]; then
    echo "ERROR: VNC_PASSWORD (or VNC_PW) must be set when ENABLE_NOVNC is enabled" >&2
    exit 1
  fi
  VNCPASS_BIN="$(command -v tigervncpasswd || command -v vncpasswd || true)"
  if [ -z "$VNCPASS_BIN" ]; then
    echo "ERROR: tigervncpasswd (or vncpasswd) binary not found; refusing to start VNC" >&2
    exit 1
  fi
  if ! (umask 077 && printf '%s\n' "$VNC_PASSWORD" | "$VNCPASS_BIN" -f > /tmp/.vncpasswd) || [ ! -f /tmp/.vncpasswd ] || [ ! -s /tmp/.vncpasswd ]; then
    rm -f /tmp/.vncpasswd /run/fp-vnc.secret
    echo "ERROR: Failed to generate non-empty VNC password file /tmp/.vncpasswd" >&2
    exit 1
  fi
  if [ "${#VNC_PASSWORD}" -gt 8 ]; then
    echo "INFO: RFB VncAuth protocol uses the first 8 characters of VNC_PASSWORD; perimeter auth is enforced by full-length ADMIN_PASSWORD + Caddy forward_auth." >&2
  fi
  chmod 600 /tmp/.vncpasswd
  (
    umask 077
    printf '%s' "$VNC_PASSWORD" > /run/fp-vnc.secret
  )
  chmod 600 /run/fp-vnc.secret
  unset VNC_PASSWORD VNC_PW
  env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW \
    x0tigervncserver -display :99 -desktop "Fingerprint Browser" -localhost yes -rfbport 5900 -SecurityTypes VncAuth -PasswordFile /tmp/.vncpasswd -AlwaysShared=1 -AcceptSetDesktopSize=1 -FrameRate=15 -BlacklistThreshold=20 -BlacklistTimeout=5 >/tmp/x0vnc.log 2>&1 &
  env -u ADMIN_PASSWORD -u ADMIN_PW -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN -u VNC_PASSWORD -u VNC_PW -u RDP_PASSWORD -u RDP_PW \
    websockify --file-only --heartbeat=20 --web /usr/share/novnc 6080 127.0.0.1:5900 >/tmp/novnc.log 2>&1 &
else
  unset VNC_PASSWORD VNC_PW
fi

sleep 0.4

# 4. Run multi-workspace browser manager & proxy relay as PID 1 (container survives closing Chrome windows!)
exec python3 /usr/local/bin/fp_manager.py
