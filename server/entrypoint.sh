#!/bin/sh
set -e
: "${FP_SEED:=10042001}"
: "${FP_PLATFORM:=windows}"
: "${FP_LANG:=en-US}"
: "${FP_TIMEZONE:=UTC}"
: "${RDP_USER:=admin}"
: "${ENABLE_NOVNC:=true}"
: "${VNC_PASSWORD:=${VNC_PW:-}}"
: "${RDP_PASSWORD:=${VNC_PASSWORD:-}}"
: "${CDP_TOKEN:=}"
: "${SCREEN_SIZE:=1920,1080}"
export SCREEN_SIZE
: "${GL_BACKEND:=gl}"
: "${TLS_CN:=fp-browser.local}"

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
mkdir -p /run/xrdp/sockdir/0 /run/dbus /tmp/runtime-root /tmp/.X11-unix
chmod 1777 /run/xrdp /run/xrdp/sockdir /run/xrdp/sockdir/0 /tmp/.X11-unix
chmod 700 /tmp/runtime-root
export XDG_RUNTIME_DIR=/tmp/runtime-root
export LP_NUM_THREADS=4

# Initialize internal service token & curl header config (0600, never exposed in ps aux)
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

# Chromium managed isolation policy: block file:// and loopback ports except built-in console/fp-check (:9300)
mkdir -p /etc/chromium/policies/managed
cat << 'POLICYEOF' > /etc/chromium/policies/managed/fp-isolation.json
{
  "URLBlocklist": [
    "file://*",
    "filesystem://*",
    "127.0.0.1",
    "localhost",
    "[::1]",
    "0.0.0.0"
  ],
  "URLAllowlist": [
    "http://127.0.0.1:9300"
  ]
}
POLICYEOF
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

# Configure /etc/xrdp/gfx.toml: 20fps H.264 capped <= 1.6 Mbps + tiny VBV buffer eliminates WAN video/animation bufferbloat
cat << 'GFXEOF' > /etc/xrdp/gfx.toml
[codec]
order = [ "H.264", "RFX" ]
h264_encoder = "x264"

[x264.default]
preset = "ultrafast"
tune = "zerolatency"
profile = "main"
vbv_max_bitrate = 1_600
vbv_buffer_size = 110
fps_num = 20
fps_den = 1
threads = 2

[x264.lan]
preset = "ultrafast"
tune = "zerolatency"
profile = "main"
vbv_max_bitrate = 2_400
vbv_buffer_size = 160
threads = 2

[x264.wan]
preset = "ultrafast"
tune = "zerolatency"
profile = "main"
vbv_max_bitrate = 1_600
vbv_buffer_size = 110
threads = 2

[x264.broadband_high]
preset = "ultrafast"
tune = "zerolatency"
profile = "main"
vbv_max_bitrate = 1_600
vbv_buffer_size = 110
threads = 2

[x264.satellite]
preset = "ultrafast"
tune = "zerolatency"
profile = "main"
vbv_max_bitrate = 1_400
vbv_buffer_size = 100
threads = 2

[x264.broadband_low]
preset = "ultrafast"
tune = "zerolatency"
profile = "main"
vbv_max_bitrate = 1_200
vbv_buffer_size = 90
threads = 2

[x264.modem]
preset = "ultrafast"
tune = "zerolatency"
profile = "main"
vbv_max_bitrate = 900
vbv_buffer_size = 80
threads = 2
GFXEOF

# Configure xrdp v0.10.6.1 with code=20 (EGFX H.264) attached directly to persistent Xorg :99 via UNIX socket
ln -sf /etc/xrdp/km-00000409.ini /etc/xrdp/km-00000804.ini
cat << 'XRDPEOF' > /etc/xrdp/xrdp.ini
[Globals]
ini_version=1
fork=true
port=3389
use_vsock=false
tcp_nodelay=true
tcp_keepalive=true
security_layer=negotiate
crypt_level=high
certificate=/etc/xrdp/cert.pem
key_file=/etc/xrdp/key.pem
ssl_protocols=TLSv1.2, TLSv1.3
autorun=Shared-Browser
allow_channels=true
allow_multimon=true
bitmap_cache=true
bitmap_compression=true
bulk_compression=true
hidelogwindow=false
max_bpp=32
new_cursors=true
use_fastpath=both
grey=e1e1e1
dark_grey=b4b4b4
blue=0078d7
dark_blue=0078d7
white=ffffff
black=000000
ls_title=Shared Fingerprint Browser
ls_top_window_bg_color=003057
ls_width=350
ls_height=360
ls_bg_color=f0f0f0
ls_logo_filename=/usr/share/xrdp/xrdp_logo.bmp
ls_logo_transform=scale
ls_logo_width=240
ls_logo_height=100
ls_logo_x_pos=55
ls_logo_y_pos=25
ls_label_x_pos=30
ls_label_width=68
ls_input_x_pos=110
ls_input_width=210
ls_input_y_pos=158
ls_btn_ok_x_pos=142
ls_btn_ok_y_pos=308
ls_btn_ok_width=85
ls_btn_ok_height=30
ls_btn_cancel_x_pos=237
ls_btn_cancel_y_pos=308
ls_btn_cancel_width=85
ls_btn_cancel_height=30

[Logging]
LogFile=/tmp/xrdp.log
LogLevel=INFO
EnableSyslog=false

[Channels]
rdpdr=true
rdpsnd=false
drdynvc=true
cliprdr=true
rail=false
xrdpvr=false
tcutils=false

[Shared-Browser]
name=Shared-Browser
lib=libxup.so
port=/run/xrdp/sockdir/xrdp_display_99
code=20
username=ask
password=ask
pamusername=same
pampassword=same
chansrvport=DISPLAY(99)
h264_frame_interval=50
rfx_frame_interval=60
normal_frame_interval=80
XRDPEOF

# Configure noVNC brand favicon, modern UI stylesheet, index redirect & in-memory VncAuth SSO handoff
if [ -d /usr/share/novnc ]; then
  cat << 'FAVEOF' > /usr/share/novnc/fp-favicon.svg
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
  <rect x="1" y="1" width="30" height="30" rx="8" fill="#18181b"/>
  <rect x="1.5" y="1.5" width="29" height="29" rx="7.5" fill="none" stroke="#3f3f46" stroke-width="1"/>
  <path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v1.2" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>
  <path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v3.2" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>
  <path d="M16 15.6v6.8" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>
  <circle cx="24.5" cy="24.5" r="4.8" fill="#10b981" stroke="#18181b" stroke-width="2"/>
</svg>
FAVEOF
  chmod 644 /usr/share/novnc/fp-favicon.svg

  cat << 'NVEOF' > /usr/share/novnc/index.html
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#18181b">
<title>指纹桌面</title>
<link rel="icon" type="image/svg+xml" href="fp-favicon.svg?v=215">
<style>html,body{margin:0;height:100%;background:#0c0d10;}</style>
<script>
try {
  localStorage.removeItem("password");
  localStorage.setItem("resize", "scale");
  localStorage.setItem("view_clip", "false");
  localStorage.removeItem("noVNC_setting_password");
  localStorage.removeItem("noVNC_setting_resize");
  localStorage.removeItem("noVNC_setting_clip");
} catch (e) {}
window.location.replace("vnc.html?autoconnect=true&resize=scale&reconnect=true&reconnect_delay=1000&quality=4&compression=6");
</script>
</head>
<body></body>
</html>
NVEOF
  chmod 644 /usr/share/novnc/index.html

  cat << 'DEFEOF' > /usr/share/novnc/defaults.json
{"resize": "scale"}
DEFEOF
  chmod 644 /usr/share/novnc/defaults.json

  cat << 'FPUICSSEOF' > /usr/share/novnc/fp-ui.css
@charset "UTF-8";
/* Fingerprint Browser — Minimalist UI theme for noVNC 1.6 */
:root {
    --fp-sans: -apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
    --fp-bg: #0c0d10;
    --fp-dock: rgba(24, 24, 27, 0.92);
    --fp-dock-border: rgba(255, 255, 255, 0.11);
    --fp-card: #ffffff;
    --fp-border: #e4e4e7;
    --fp-fg: #09090b;
    --fp-fg-2: #3f3f46;
    --fp-muted: #71717a;
    --fp-accent: #18181b;
    --fp-green: #10b981;
    --fp-amber: #f59e0b;
    --fp-red: #ef4444;
    font-family: var(--fp-sans);
    -webkit-font-smoothing: antialiased;
}

body {
    background-color: var(--fp-bg);
    font-family: var(--fp-sans);
}

#noVNC_container {
    background-color: var(--fp-bg);
    border-radius: 0;
}

/* Loading / Connecting Overlay */
#noVNC_transition {
    background: rgba(12, 13, 16, 0.84);
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    gap: 14px;
    transition: opacity 0.22s ease, visibility 0.22s ease;
}

.noVNC_spinner,
.noVNC_spinner::before,
.noVNC_spinner::after {
    animation: none;
    box-shadow: none;
}

.noVNC_spinner {
    width: 28px;
    height: 28px;
    border-radius: 50%;
    border: 2.5px solid rgba(255, 255, 255, 0.16);
    border-top-color: #ffffff;
    animation: fpSpin 0.72s linear infinite;
}

.noVNC_spinner::before,
.noVNC_spinner::after {
    display: none;
}

@keyframes fpSpin {
    to { transform: rotate(360deg); }
}

#noVNC_transition_text {
    font-size: 13.5px;
    font-weight: 500;
    color: #e4e4e7;
    letter-spacing: 0.01em;
}

#noVNC_cancel_reconnect_button {
    margin-top: 4px;
    height: 32px;
    padding: 0 14px;
    border-radius: 7px;
    border: 1px solid rgba(255, 255, 255, 0.18);
    background: rgba(255, 255, 255, 0.08);
    color: #f4f4f5;
    font-family: var(--fp-sans);
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.14s ease, border-color 0.14s ease;
}

#noVNC_cancel_reconnect_button:hover {
    background: rgba(255, 255, 255, 0.16);
    border-color: rgba(255, 255, 255, 0.28);
}

/* Floating Centered Status Pill */
#noVNC_status {
    top: 12px;
    left: 50%;
    width: auto;
    max-width: min(440px, calc(100vw - 32px));
    padding: 7px 14px;
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.12);
    background: rgba(24, 24, 27, 0.9);
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.3);
    color: #f4f4f5;
    font-size: 12.5px;
    font-weight: 500;
    line-height: 1.4;
    align-items: center;
    gap: 8px;
    transform: translate(-50%, -22px);
    transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.22s ease, visibility 0.22s ease;
}

#noVNC_status.noVNC_open {
    transform: translate(-50%, 0);
}

#noVNC_status::before,
#noVNC_status.noVNC_status_normal::before,
#noVNC_status.noVNC_status_warn::before,
#noVNC_status.noVNC_status_error::before {
    content: "";
    display: inline-block;
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex: 0 0 7px;
    margin: 0;
    background: var(--fp-green);
}

#noVNC_status.noVNC_status_normal {
    background: rgba(24, 24, 27, 0.9);
}

#noVNC_status.noVNC_status_warn {
    background: rgba(24, 24, 27, 0.92);
    border-color: rgba(245, 158, 11, 0.38);
}

#noVNC_status.noVNC_status_warn::before {
    background: var(--fp-amber);
}

#noVNC_status.noVNC_status_error {
    background: rgba(24, 24, 27, 0.95);
    border-color: rgba(239, 68, 68, 0.45);
}

#noVNC_status.noVNC_status_error::before {
    background: var(--fp-red);
}

/* Left / Right Edge Control Dock */
:root.noVNC_connected #noVNC_control_bar_anchor.noVNC_idle {
    opacity: 0.36;
}

:root.noVNC_connected #noVNC_control_bar_anchor:hover {
    opacity: 1;
}

#noVNC_control_bar {
    background-color: #18181b;
    border: 1px solid var(--fp-dock-border);
    border-left: 0;
    border-radius: 0 12px 12px 0;
    transition: left 0.24s cubic-bezier(0.16, 1, 0.3, 1), box-shadow 0.24s ease;
}

#noVNC_control_bar.noVNC_open {
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.38);
}

#noVNC_control_bar::before,
#noVNC_control_bar.noVNC_open::before {
    box-shadow: none;
}

.noVNC_right #noVNC_control_bar {
    border-left: 1px solid var(--fp-dock-border);
    border-right: 0;
    border-radius: 12px 0 0 12px;
}

#noVNC_control_bar_handle {
    height: 46px;
    border-radius: 8px;
    background-color: rgba(24, 24, 27, 0.86);
    background-image: none;
    border: 1px solid rgba(255, 255, 255, 0.14);
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.28);
    transition: background-color 0.18s ease, opacity 0.18s ease;
}

#noVNC_control_bar_handle:hover {
    background-color: #27272a;
}

#noVNC_control_bar_handle:after {
    top: 20px;
}

#noVNC_control_bar > .noVNC_scroll {
    position: relative;
    z-index: 1;
    background: #18181b;
    border-radius: inherit;
    padding: 8px 8px;
}

#noVNC_control_bar > .noVNC_scroll > * {
    margin: 6px auto;
}

#noVNC_control_bar .noVNC_logo {
    margin: 4px auto 6px;
    padding: 0;
    line-height: 1;
    color: #ffffff;
    font-family: var(--fp-sans);
    text-shadow: none;
    display: flex;
    align-items: center;
    justify-content: center;
    width: 32px;
    height: 32px;
}

#noVNC_control_bar .noVNC_logo svg {
    width: 22px;
    height: 22px;
    display: block;
}

.noVNC_logo + hr {
    border-top: 1px solid rgba(255, 255, 255, 0.12);
    margin: 6px 2px !important;
}

#noVNC_control_bar .noVNC_button {
    width: 34px;
    height: 34px;
    padding: 6px;
    border: 1px solid transparent;
    border-radius: 8px;
    background: transparent;
    box-sizing: border-box;
    transition: background 0.14s ease, border-color 0.14s ease, opacity 0.14s ease;
    opacity: 0.88;
}

#noVNC_control_bar .noVNC_button:hover {
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.08);
    opacity: 1;
}

#noVNC_control_bar .noVNC_button.noVNC_selected {
    background: rgba(255, 255, 255, 0.2);
    border-color: rgba(255, 255, 255, 0.22);
    opacity: 1;
}

#noVNC_control_bar .fp-dock-link {
    display: flex !important;
    align-items: center;
    justify-content: center;
    text-decoration: none;
    color: #f4f4f5;
}

#noVNC_control_bar .fp-dock-link svg {
    width: 18px;
    height: 18px;
    display: block;
}

#noVNC_control_bar_hint {
    box-shadow: 0 0 12px rgba(0, 0, 0, 0.4), inset 0 0 10px 6px rgba(37, 99, 235, 0.55);
}

/* Panels (Settings, Clipboard, Credentials, Verify) — Baseline v2 Light Card */
.noVNC_panel {
    padding: 16px;
    background: var(--fp-card);
    color: var(--fp-fg);
    border: 1px solid var(--fp-border);
    border-radius: 10px;
    box-shadow: 0 16px 40px rgba(9, 9, 11, 0.24), 0 1px 3px rgba(9, 9, 11, 0.08);
    font-family: var(--fp-sans);
    font-size: 12.5px;
    transition: transform 0.2s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.2s ease, visibility 0.2s ease;
}

.noVNC_panel hr {
    border-top: 1px solid #f1f1f3;
}

.noVNC_panel .noVNC_heading {
    background-color: var(--fp-accent);
    color: #ffffff;
    border-radius: 7px;
    padding: 7px 11px;
    font-size: 13.5px;
    font-weight: 600;
    letter-spacing: -0.01em;
    gap: 8px;
}

.noVNC_panel .noVNC_heading img {
    width: 16px;
    height: 16px;
}

.noVNC_panel .noVNC_subheading {
    color: var(--fp-muted);
    font-size: 12px;
    margin: 6px 0 8px;
}

.noVNC_panel textarea,
.noVNC_panel select,
.noVNC_panel input[type="text"],
.noVNC_panel input[type="password"],
.noVNC_panel input[type="number"] {
    border: 1px solid var(--fp-border);
    border-radius: 6px;
    padding: 5px 9px;
    background: #ffffff;
    color: var(--fp-fg);
    font-family: var(--fp-sans);
    font-size: 12.5px;
    outline: none;
    transition: border-color 0.12s ease;
}

.noVNC_panel textarea:focus,
.noVNC_panel select:focus,
.noVNC_panel input[type="text"]:focus,
.noVNC_panel input[type="password"]:focus,
.noVNC_panel input[type="number"]:focus {
    border-color: var(--fp-fg-2);
}

.noVNC_panel input[type="submit"],
.noVNC_panel input[type="button"],
.noVNC_panel button {
    border-radius: 6px;
    border: 1px solid var(--fp-border);
    background: #ffffff;
    color: var(--fp-fg);
    padding: 6px 12px;
    font-family: var(--fp-sans);
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.12s ease, border-color 0.12s ease;
}

.noVNC_panel input[type="submit"] {
    background: var(--fp-accent);
    border-color: var(--fp-accent);
    color: #ffffff;
}

.noVNC_panel input[type="submit"]:hover {
    background: #27272a;
}

.noVNC_panel input[type="button"]:hover,
.noVNC_panel button:hover {
    background: #f4f4f5;
    border-color: #d4d4d8;
}

#noVNC_modifiers {
    background: var(--fp-dock);
    border: 1px solid var(--fp-dock-border);
    padding: 8px;
    border-radius: 10px;
}

/* Reconnect / Disconnected Card */
#noVNC_connect_dlg {
    transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.22s ease, visibility 0.22s ease;
    transform: scale(0.96);
}

#noVNC_connect_dlg.noVNC_open {
    transform: scale(1);
}

#noVNC_connect_dlg > .noVNC_logo {
    display: none !important;
}

#noVNC_connect_dlg > div {
    width: min(336px, calc(100vw - 32px));
    padding: 28px 24px 22px;
    background: #18181b;
    border: 1px solid #27272a;
    border-radius: 14px;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.5);
    text-align: center;
    font-size: 13px;
    color: #f4f4f5;
}

#noVNC_connect_dlg .fp-connect-head {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 8px;
    margin: 0 0 20px;
    padding: 0;
    background: transparent;
    border: 0;
    border-radius: 0;
    box-shadow: none;
}

.fp-connect-badge {
    width: 40px;
    height: 40px;
    border-radius: 10px;
    background: #27272a;
    border: 1px solid #3f3f46;
    display: inline-flex;
    align-items: center;
    justify-content: center;
}

.fp-connect-badge svg {
    width: 22px;
    height: 22px;
}

.fp-connect-title {
    margin: 0;
    font-size: 15px;
    font-weight: 600;
    color: #fafafa;
    letter-spacing: -0.01em;
}

.fp-connect-sub {
    margin: 0;
    font-size: 12.5px;
    color: #a1a1aa;
    line-height: 1.5;
}

#noVNC_connect_button {
    width: 100%;
    height: 38px;
    padding: 0 16px;
    border: 0;
    border-radius: 8px;
    background: #ffffff;
    color: #09090b;
    font-family: var(--fp-sans);
    font-size: 13px;
    font-weight: 600;
    gap: 7px;
    transition: background 0.14s ease, transform 0.1s ease;
}

#noVNC_connect_button:hover {
    background: #e4e4e7;
}

#noVNC_connect_button img {
    display: none;
}

.fp-connect-panel-link {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    margin-top: 12px;
    font-size: 12.5px;
    color: #a1a1aa;
    text-decoration: none;
    transition: color 0.14s ease;
}

.fp-connect-panel-link:hover {
    color: #ffffff;
}

/* Fallback Error Box */
#noVNC_fallback_error > div {
    border-radius: 12px;
    box-shadow: 0 20px 48px rgba(0, 0, 0, 0.45);
    background: rgba(24, 24, 27, 0.96);
    border: 1px solid rgba(239, 68, 68, 0.45);
    font-family: var(--fp-sans);
}
FPUICSSEOF
  chmod 644 /usr/share/novnc/fp-ui.css

  cat << 'FPSSOEOF' > /usr/share/novnc/fp-sso.js
import UI from "./app/ui.js";

const origConnect = UI.connect;
const origDisconnect = UI.disconnect;
const origCancelReconnect = UI.cancelReconnect;
const origCredentials = UI.credentials;
const origConnectFinished = UI.connectFinished;
const origDisconnectFinished = UI.disconnectFinished;
const origSecurityFailed = UI.securityFailed;
const origUpdateDesktopName = UI.updateDesktopName;
const origUpdateVisualState = UI.updateVisualState;
const origShowStatus = UI.showStatus;

const FP_BRAND_TITLE = "指纹桌面";
const MAX_AUTO_CONNECT_ATTEMPTS = 5;
const HANDSHAKE_STALL_MS = 12000;
const OVERALL_CONNECT_TIMEOUT_MS = 24000;
const SSO_FETCH_TIMEOUT_MS = 5000;

try {
    if (localStorage.getItem("resize") === "remote") {
        localStorage.setItem("resize", "scale");
    }
    localStorage.removeItem("password");
    localStorage.removeItem("noVNC_setting_password");
    localStorage.removeItem("noVNC_setting_resize");
    localStorage.removeItem("noVNC_setting_clip");
} catch (_) {}

const FP_DESKTOP_MARK_SVG =
    '<svg viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg">' +
    '<path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v1.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>' +
    '<path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v4.2" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>' +
    '<path d="M16 15.6v6.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>' +
    '</svg>';

const FP_PANEL_ICON_SVG =
    '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" xmlns="http://www.w3.org/2000/svg">' +
    '<rect x="3" y="3" width="5.5" height="5.5" rx="1.2"/>' +
    '<rect x="11.5" y="3" width="5.5" height="5.5" rx="1.2"/>' +
    '<rect x="3" y="11.5" width="5.5" height="5.5" rx="1.2"/>' +
    '<rect x="11.5" y="11.5" width="5.5" height="5.5" rx="1.2"/>' +
    '</svg>';

const abandonedRfbs = new WeakSet();
let ssoAttemptedRfb = null;
let ssoFailedOnce = false;
let prefetchedCredRfb = null;
let prefetchedCredPromise = null;
let currentVisualState = "connecting";
let lastFaviconDot = "";
let settingTitle = false;

let autoConnectAttempt = 0;
let userDisconnected = false;
let watchdogTimer = null;
let overallTimer = null;
let watchdogForceTimer = null;
let retryTimer = null;
let watchdogAbortingRfb = null;
let customTransitionMsg = "";

function clearConnectTimers() {
    if (watchdogTimer !== null) {
        clearTimeout(watchdogTimer);
        watchdogTimer = null;
    }
    if (overallTimer !== null) {
        clearTimeout(overallTimer);
        overallTimer = null;
    }
    if (watchdogForceTimer !== null) {
        clearTimeout(watchdogForceTimer);
        watchdogForceTimer = null;
    }
    if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
    }
    if (UI.reconnectCallback !== null && UI.reconnectCallback !== undefined) {
        clearTimeout(UI.reconnectCallback);
        UI.reconnectCallback = null;
    }
}

function buildNextUrl() {
    try {
        const params = new URLSearchParams(window.location.search || "");
        if (params.get("resize") === "remote") {
            params.set("resize", "scale");
        }
        const qs = params.toString();
        return window.location.pathname + (qs ? ("?" + qs) : "");
    } catch (_) {
        const rawSearch = String(window.location.search || "").replace(/([?&])resize=remote(?=&|$)/g, "$1resize=scale");
        return window.location.pathname + rawSearch;
    }
}

function redirectToPanelLogin(msg) {
    clearConnectTimers();
    customTransitionMsg = msg || "登录会话已过期，正在跳转登录…";
    origUpdateVisualState.call(UI, "reconnecting");
    localizeTransitionText("reconnecting");
    syncTabIdentity("reconnecting");
    const nextUrl = encodeURIComponent(buildNextUrl());
    window.location.replace("/panel/?next=" + nextUrl);
}

function getSocketState(rfb) {
    try {
        if (rfb && rfb._sock) {
            if (typeof rfb._sock.readyState === "string") {
                return rfb._sock.readyState;
            }
            if (rfb._sock._websocket && typeof rfb._sock._websocket.readyState === "number") {
                const rs = rfb._sock._websocket.readyState;
                if (rs === 0) return "connecting";
                if (rs === 1) return "open";
                if (rs === 2) return "closing";
                return "closed";
            }
        }
    } catch (_) {}
    return "unknown";
}

function buildFaviconDataUri(dotColor) {
    const svg =
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">' +
        '<rect x="1" y="1" width="30" height="30" rx="8" fill="#18181b"/>' +
        '<rect x="1.5" y="1.5" width="29" height="29" rx="7.5" fill="none" stroke="#3f3f46" stroke-width="1"/>' +
        '<path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v1.2" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>' +
        '<path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v3.2" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>' +
        '<path d="M16 15.6v6.8" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>' +
        '<circle cx="24.5" cy="24.5" r="4.8" fill="' + dotColor + '" stroke="#18181b" stroke-width="2"/>' +
        '</svg>';
    return "data:image/svg+xml," + encodeURIComponent(svg);
}

function desiredTitleForState(state) {
    if (state === "connected") {
        return FP_BRAND_TITLE;
    }
    if (state === "disconnected") {
        return "已断开 · " + FP_BRAND_TITLE;
    }
    return "连接中 · " + FP_BRAND_TITLE;
}

function desiredDotForState(state) {
    if (state === "connected") {
        return "#10b981";
    }
    if (state === "disconnected") {
        return "#71717a";
    }
    return "#f59e0b";
}

function syncTabIdentity(state) {
    if (state) {
        currentVisualState = state;
    }
    const targetTitle = desiredTitleForState(currentVisualState);
    if (document.title !== targetTitle) {
        settingTitle = true;
        try {
            document.title = targetTitle;
        } finally {
            settingTitle = false;
        }
    }
    const dot = desiredDotForState(currentVisualState);
    if (dot !== lastFaviconDot) {
        lastFaviconDot = dot;
        let link = document.getElementById("fpFavicon") || document.querySelector('link[rel="icon"]');
        if (!link) {
            link = document.createElement("link");
            link.id = "fpFavicon";
            link.rel = "icon";
            link.type = "image/svg+xml";
            document.head.appendChild(link);
        }
        link.type = "image/svg+xml";
        link.href = buildFaviconDataUri(dot);
    }
}

function localizeTransitionText(state) {
    const el = document.getElementById("noVNC_transition_text");
    if (!el) return;
    if (customTransitionMsg && (state === "connecting" || state === "reconnecting")) {
        el.textContent = customTransitionMsg;
    } else if (state === "connecting" || state === "loading") {
        el.textContent = "正在连接远程桌面…";
    } else if (state === "reconnecting") {
        el.textContent = "正在重新连接远程桌面…";
    } else if (state === "disconnecting") {
        el.textContent = "正在断开连接…";
    }
    const cancelBtn = document.getElementById("noVNC_cancel_reconnect_button");
    if (cancelBtn) {
        cancelBtn.value = "取消重连";
    }
}

function formatStatusText(raw) {
    const txt = String(raw || "").trim();
    if (!txt) return "";
    const low = txt.toLowerCase();
    if (low.includes("connected (encrypted)") || txt.includes("已加密")) {
        return "已连接 · " + FP_BRAND_TITLE + "（已加密）";
    }
    if (low.includes("connected (unencrypted)") || txt.includes("未加密")) {
        return "已连接 · " + FP_BRAND_TITLE;
    }
    if (txt.includes("已连接")) {
        return "已连接 · " + FP_BRAND_TITLE;
    }
    if (low === "disconnected" || txt === "已断开连接" || txt === "已断开") {
        return "远程桌面已断开";
    }
    if (low.includes("failed to connect") || txt.includes("连接服务器失败") || txt.includes("无法连接到服务器")) {
        return "无法连接到远程桌面，请点击重新连接";
    }
    if (low.includes("credentials are required") || txt.includes("需要凭据") || txt.includes("需要认证")) {
        return "需要验证远程桌面凭据";
    }
    return txt;
}

function enhanceNoVncDom() {
    const barLogo = document.querySelector("#noVNC_control_bar .noVNC_logo");
    if (barLogo && !barLogo.dataset.fpBranded) {
        barLogo.dataset.fpBranded = "1";
        barLogo.title = "指纹浏览器远程桌面";
        barLogo.innerHTML = FP_DESKTOP_MARK_SVG;
    }

    const scrollBox = document.querySelector("#noVNC_control_bar > .noVNC_scroll");
    if (scrollBox && !document.getElementById("fp_panel_btn")) {
        const panelLink = document.createElement("a");
        panelLink.id = "fp_panel_btn";
        panelLink.className = "noVNC_button fp-dock-link";
        panelLink.href = "/panel/";
        panelLink.target = "_blank";
        panelLink.rel = "noopener";
        panelLink.title = "打开工作区控制台 (/panel/)";
        panelLink.setAttribute("aria-label", "打开工作区控制台");
        panelLink.innerHTML = FP_PANEL_ICON_SVG;
        panelLink.addEventListener("click", () => {
            try { UI.closeControlbar(); } catch (_) {}
        });
        const hr = scrollBox.querySelector("hr");
        if (hr && hr.nextSibling) {
            scrollBox.insertBefore(panelLink, hr.nextSibling);
        } else {
            scrollBox.appendChild(panelLink);
        }
    }

    const connectCard = document.querySelector("#noVNC_connect_dlg > div");
    if (connectCard && !connectCard.dataset.fpBranded) {
        connectCard.dataset.fpBranded = "1";
        const head = document.createElement("header");
        head.className = "fp-connect-head";
        head.innerHTML =
            '<span class="fp-connect-badge">' + FP_DESKTOP_MARK_SVG + '</span>' +
            '<h2 class="fp-connect-title">指纹浏览器远程桌面</h2>' +
            '<p class="fp-connect-sub">桌面会话当前未连接，点击下方按钮即可重新接入</p>';
        connectCard.insertBefore(head, connectCard.firstChild);

        const connectBtn = document.getElementById("noVNC_connect_button");
        if (connectBtn) {
            connectBtn.textContent = "重新连接桌面";
        }

        const panelAnchor = document.createElement("a");
        panelAnchor.className = "fp-connect-panel-link";
        panelAnchor.href = "/panel/";
        panelAnchor.textContent = "前往工作区控制台 →";
        connectCard.appendChild(panelAnchor);
    }

    const titleEl = document.querySelector("title");
    if (titleEl && !titleEl.dataset.fpObserved) {
        titleEl.dataset.fpObserved = "1";
        const observer = new MutationObserver(() => {
            if (!settingTitle) {
                syncTabIdentity();
            }
        });
        observer.observe(titleEl, { childList: true, characterData: true, subtree: true });
    }

    syncTabIdentity(currentVisualState);
    localizeTransitionText(currentVisualState);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", enhanceNoVncDom, { once: true });
} else {
    enhanceNoVncDom();
}

function clearPrefetchedCreds(rfb) {
    if (!rfb || rfb === prefetchedCredRfb) {
        prefetchedCredRfb = null;
        prefetchedCredPromise = null;
    }
}

function clearSsoRfbCreds(rfb) {
    clearPrefetchedCreds(rfb);
    try {
        if (rfb && typeof rfb === "object" && "_rfbCredentials" in rfb) {
            rfb._rfbCredentials = {};
        }
    } catch (_) {}
    if (rfb && rfb === ssoAttemptedRfb) {
        UI.reconnectPassword = null;
    }
}

async function isAdminSessionExpired() {
    let ctrl = null;
    let t = null;
    try {
        if (typeof AbortController !== "undefined") {
            ctrl = new AbortController();
            t = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, 3500);
        }
        const res = await fetch("/panel/api/auth/session", {
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            headers: { "Accept": "application/json" },
            signal: ctrl ? ctrl.signal : undefined
        });
        return res.status === 401;
    } catch (_) {
        return false;
    } finally {
        if (t !== null) clearTimeout(t);
    }
}

async function fetchSsoVncPassword() {
    let ctrl = null;
    let timer = null;
    try {
        if (typeof AbortController !== "undefined") {
            ctrl = new AbortController();
            timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, SSO_FETCH_TIMEOUT_MS);
        }
        const signal = ctrl ? ctrl.signal : undefined;
        const sessRes = await fetch("/panel/api/auth/session", {
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            headers: { "Accept": "application/json" },
            signal
        });
        if (sessRes.status === 401) {
            return { password: null, status: 401, permanent: true };
        }
        if (!sessRes.ok) {
            return { password: null, status: sessRes.status, permanent: false };
        }
        const sessData = await sessRes.json().catch(() => null);
        const csrf = sessData && typeof sessData.csrf_token === "string"
            ? sessData.csrf_token
            : "";
        if (!csrf) {
            return { password: null, status: sessRes.status, permanent: false };
        }
        const credRes = await fetch("/panel/api/auth/vnc-credential", {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf
            },
            body: "{}",
            signal
        });
        if (credRes.status === 401) {
            return { password: null, status: 401, permanent: true };
        }
        if (credRes.status === 404) {
            return { password: null, status: 404, permanent: true };
        }
        if (!credRes.ok) {
            return { password: null, status: credRes.status, permanent: false };
        }
        const credData = await credRes.json().catch(() => null);
        if (credData && credData.ok && typeof credData.password === "string" && credData.password.length > 0) {
            return { password: credData.password, status: 200, permanent: false };
        }
        return { password: null, status: credRes.status, permanent: false };
    } catch (_) {
        return { password: null, status: 0, permanent: false };
    } finally {
        if (timer !== null) clearTimeout(timer);
    }
}

function scheduleAutoRetry(delayMs, msg) {
    clearConnectTimers();
    customTransitionMsg = msg;
    origUpdateVisualState.call(UI, "reconnecting");
    localizeTransitionText("reconnecting");
    syncTabIdentity("reconnecting");
    retryTimer = setTimeout(() => {
        retryTimer = null;
        if (userDisconnected || UI.connected) return;
        const idx = autoConnectAttempt + 1;
        customTransitionMsg = "正在重试连接远程桌面（" + idx + "/" + MAX_AUTO_CONNECT_ATTEMPTS + "）…";
        UI.connect(null, UI.reconnectPassword);
    }, delayMs);
}

function handleAutoRetryAfterFailure(wasTimeout) {
    clearConnectTimers();
    if (userDisconnected) {
        customTransitionMsg = "";
        origDisconnectFinished.call(UI, { detail: { clean: true } });
        syncTabIdentity("disconnected");
        return;
    }
    const allowRetry = UI.getSetting("reconnect", false) === true && !ssoFailedOnce;
    autoConnectAttempt += 1;
    if (allowRetry && autoConnectAttempt < MAX_AUTO_CONNECT_ATTEMPTS) {
        const nextIdx = autoConnectAttempt + 1;
        const msg = wasTimeout
            ? "连接握手超时，正在自动重试（" + nextIdx + "/" + MAX_AUTO_CONNECT_ATTEMPTS + "）…"
            : "连接异常中断，正在自动重试（" + nextIdx + "/" + MAX_AUTO_CONNECT_ATTEMPTS + "）…";
        scheduleAutoRetry(wasTimeout ? 280 : 600, msg);
        return;
    }
    customTransitionMsg = "";
    UI.connected = false;
    UI.rfb = undefined;
    const prevInhibit = UI.inhibitReconnect;
    UI.inhibitReconnect = true;
    origDisconnectFinished.call(UI, { detail: { clean: false } });
    UI.inhibitReconnect = prevInhibit;
    UI.showStatus(
        wasTimeout ? "连接握手多次超时，请检查代理链路或点击重新连接" : "无法连接到远程桌面，请点击重新连接",
        "error"
    );
    syncTabIdentity("disconnected");
}

function abortStalledConnect(activeRfb) {
    if (UI.rfb !== activeRfb || UI.connected || userDisconnected || abandonedRfbs.has(activeRfb)) {
        return;
    }
    clearConnectTimers();
    clearPrefetchedCreds(activeRfb);
    watchdogAbortingRfb = activeRfb;
    try {
        activeRfb.disconnect();
    } catch (_) {}
    if (watchdogAbortingRfb === activeRfb) {
        watchdogForceTimer = setTimeout(() => {
            watchdogForceTimer = null;
            if (watchdogAbortingRfb === activeRfb) {
                watchdogAbortingRfb = null;
                abandonedRfbs.add(activeRfb);
                if (UI.rfb === activeRfb) {
                    UI.rfb = undefined;
                }
                handleAutoRetryAfterFailure(true);
            }
        }, 350);
    }
}

UI.connect = function fpSsoConnect(event, password) {
    if (typeof UI.rfb !== "undefined") {
        return;
    }
    clearConnectTimers();
    clearPrefetchedCreds();
    if (event) {
        autoConnectAttempt = 0;
        ssoFailedOnce = false;
        customTransitionMsg = "";
    }
    userDisconnected = false;
    try {
        if (typeof UI.getSetting === "function" && UI.getSetting("resize") === "remote") {
            if (typeof UI.updateSetting === "function") {
                UI.updateSetting("resize", "scale");
            } else {
                const resizeEl = document.getElementById("noVNC_setting_resize");
                if (resizeEl) resizeEl.value = "scale";
            }
            try {
                localStorage.setItem("resize", "scale");
                localStorage.removeItem("noVNC_setting_resize");
            } catch (_) {}
        }
        if (window.location && typeof window.location.search === "string" && /([?&])resize=remote(?=&|$)/.test(window.location.search)) {
            if (window.history && typeof window.history.replaceState === "function") {
                window.history.replaceState(null, "", buildNextUrl());
            }
        }
    } catch (_) {}
    const res = origConnect.call(UI, event, password);
    const activeRfb = UI.rfb;
    if (activeRfb) {
        if (!password && !ssoFailedOnce) {
            prefetchedCredRfb = activeRfb;
            prefetchedCredPromise = fetchSsoVncPassword().catch(() => ({ password: null, status: 0, permanent: false }));
        } else {
            clearPrefetchedCreds();
        }
        watchdogTimer = setTimeout(() => {
            watchdogTimer = null;
            if (UI.rfb !== activeRfb || UI.connected || userDisconnected || abandonedRfbs.has(activeRfb)) {
                return;
            }
            const sockState = getSocketState(activeRfb);
            if (sockState === "connecting" || sockState === "closing" || sockState === "closed" || sockState === "unknown") {
                abortStalledConnect(activeRfb);
            } else if (sockState === "open") {
                overallTimer = setTimeout(() => {
                    overallTimer = null;
                    abortStalledConnect(activeRfb);
                }, Math.max(2000, OVERALL_CONNECT_TIMEOUT_MS - HANDSHAKE_STALL_MS));
            } else {
                abortStalledConnect(activeRfb);
            }
        }, HANDSHAKE_STALL_MS);
    }
    return res;
};

UI.disconnect = function fpSsoDisconnect() {
    userDisconnected = true;
    if (watchdogAbortingRfb && watchdogAbortingRfb !== UI.rfb) {
        abandonedRfbs.add(watchdogAbortingRfb);
    }
    watchdogAbortingRfb = null;
    clearConnectTimers();
    clearPrefetchedCreds();
    customTransitionMsg = "";
    return origDisconnect.call(UI);
};

UI.cancelReconnect = function fpSsoCancelReconnect() {
    userDisconnected = true;
    if (watchdogAbortingRfb && watchdogAbortingRfb !== UI.rfb) {
        abandonedRfbs.add(watchdogAbortingRfb);
    }
    watchdogAbortingRfb = null;
    clearConnectTimers();
    clearPrefetchedCreds();
    customTransitionMsg = "";
    return origCancelReconnect.call(UI);
};

UI.updateDesktopName = function fpUpdateDesktopName(e) {
    UI.desktopName = FP_BRAND_TITLE;
    if (typeof origUpdateDesktopName === "function") {
        // Skip appending container hostname / "- noVNC" to document.title
    }
    syncTabIdentity();
};

UI.updateVisualState = function fpUpdateVisualState(state) {
    const res = origUpdateVisualState.call(UI, state);
    localizeTransitionText(state);
    syncTabIdentity(state);
    return res;
};

UI.showStatus = function fpShowStatus(text, statusType, time) {
    const cleanText = formatStatusText(text);
    const effectiveType = (cleanText === "远程桌面已断开" && (!statusType || statusType === "normal")) ? "warn" : statusType;
    const effectiveTime = (time === undefined && (!effectiveType || effectiveType === "normal" || cleanText === "远程桌面已断开")) ? 2200 : time;
    return origShowStatus.call(UI, cleanText, effectiveType, effectiveTime);
};

UI.credentials = async function fpSsoCredentials(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    const activeRfb = UI.rfb;
    if (!activeRfb || userDisconnected || abandonedRfbs.has(activeRfb) || activeRfb === watchdogAbortingRfb) {
        return;
    }
    const types = (e && e.detail && Array.isArray(e.detail.types)) ? e.detail.types : [];
    const wantsPasswordOnly = types.includes("password") && !types.includes("username");

    if (!wantsPasswordOnly || ssoFailedOnce || ssoAttemptedRfb === activeRfb) {
        clearConnectTimers();
        clearPrefetchedCreds(activeRfb);
        return origCredentials.call(UI, e);
    }

    ssoAttemptedRfb = activeRfb;
    const inflight = (prefetchedCredRfb === activeRfb) ? prefetchedCredPromise : null;
    clearPrefetchedCreds(activeRfb);
    let res = inflight ? await inflight : null;
    if (userDisconnected || UI.rfb !== activeRfb || abandonedRfbs.has(activeRfb) || activeRfb === watchdogAbortingRfb) {
        return;
    }
    if ((!res || !res.password) && !(res && res.permanent)) {
        res = await fetchSsoVncPassword();
        if (userDisconnected || UI.rfb !== activeRfb || abandonedRfbs.has(activeRfb) || activeRfb === watchdogAbortingRfb) {
            return;
        }
    }
    if (res && res.status === 401) {
        abandonedRfbs.add(activeRfb);
        clearConnectTimers();
        clearSsoRfbCreds(activeRfb);
        UI.connected = false;
        UI.rfb = undefined;
        try {
            activeRfb.disconnect();
        } catch (_) {}
        redirectToPanelLogin("登录会话已过期，正在跳转登录…");
        return;
    }
    let pw = (res && typeof res.password === "string" && res.password.length > 0) ? res.password : null;
    if (pw) {
        try {
            activeRfb.sendCredentials({ password: pw });
            UI.reconnectPassword = null;
        } catch (_) {
            pw = null;
            if (!userDisconnected && UI.rfb === activeRfb && !abandonedRfbs.has(activeRfb)) {
                clearConnectTimers();
                return origCredentials.call(UI, e);
            }
            return;
        }
        pw = null;
        return;
    }
    pw = null;
    if (!userDisconnected && UI.rfb === activeRfb && !abandonedRfbs.has(activeRfb)) {
        clearConnectTimers();
        return origCredentials.call(UI, e);
    }
};

UI.connectFinished = function fpSsoConnectFinished(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    if (watchdogAbortingRfb && (evTarget === watchdogAbortingRfb || UI.rfb === watchdogAbortingRfb)) {
        return;
    }
    clearConnectTimers();
    autoConnectAttempt = 0;
    watchdogAbortingRfb = null;
    customTransitionMsg = "";
    ssoFailedOnce = false;
    UI.desktopName = FP_BRAND_TITLE;
    clearSsoRfbCreds(UI.rfb);
    const res = origConnectFinished.call(UI, e);
    syncTabIdentity("connected");
    return res;
};

UI.securityFailed = function fpSsoSecurityFailed(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    if (watchdogAbortingRfb && (evTarget === watchdogAbortingRfb || UI.rfb === watchdogAbortingRfb)) {
        return;
    }
    clearConnectTimers();
    if (UI.rfb && UI.rfb === ssoAttemptedRfb) {
        ssoFailedOnce = true;
    }
    clearSsoRfbCreds(UI.rfb);
    return origSecurityFailed.call(UI, e);
};

UI.disconnectFinished = function fpSsoDisconnectFinished(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    const activeRfb = UI.rfb;
    const wasConnected = UI.connected;
    const isWatchdogAbort = Boolean(watchdogAbortingRfb && (evTarget === watchdogAbortingRfb || activeRfb === watchdogAbortingRfb));
    if (watchdogForceTimer !== null) {
        clearTimeout(watchdogForceTimer);
        watchdogForceTimer = null;
    }
    clearConnectTimers();
    clearSsoRfbCreds(activeRfb);

    if (isWatchdogAbort) {
        const abortedRfb = watchdogAbortingRfb;
        watchdogAbortingRfb = null;
        if (abortedRfb) {
            abandonedRfbs.add(abortedRfb);
        }
        UI.connected = false;
        UI.rfb = undefined;
        handleAutoRetryAfterFailure(true);
        return;
    }

    if (!wasConnected && !userDisconnected && e && e.detail && e.detail.clean === false) {
        UI.connected = false;
        UI.rfb = undefined;
        isAdminSessionExpired().then((expired) => {
            if (userDisconnected || UI.connected || UI.rfb) {
                return;
            }
            if (expired) {
                redirectToPanelLogin("登录会话已过期，正在跳转登录…");
                return;
            }
            handleAutoRetryAfterFailure(false);
        });
        return;
    }

    customTransitionMsg = "";
    const res = origDisconnectFinished.call(UI, e);
    syncTabIdentity(UI.connected ? "connected" : (UI.reconnectCallback ? "reconnecting" : "disconnected"));

    if (wasConnected && !userDisconnected) {
        isAdminSessionExpired().then((expired) => {
            if (!expired || userDisconnected || UI.connected) {
                return;
            }
            redirectToPanelLogin("登录会话已注销，正在跳转登录…");
        });
    }
    return res;
};
FPSSOEOF
  chmod 644 /usr/share/novnc/fp-sso.js

  if [ -f /usr/share/novnc/vnc.html ]; then
    python3 -c '
import re
from pathlib import Path

p = Path("/usr/share/novnc/vnc.html")
txt = p.read_text(encoding="utf-8")

# 0. Ensure UTF-8 charset is the very first tag inside <head> (websockify serves
#    text/html without a charset header, and upstream noVNC vnc.html omits
#    <meta charset="utf-8">, causing Chinese <title> to flash as mojibake on
#    first load or hard refresh before fp-sso.js updates document.title)
txt = re.sub(r"<html\s+lang=\"en\"", "<html lang=\"zh-CN\"", txt, count=1, flags=re.I)
txt = re.sub(r"[ \t]*<meta\s+charset=[^>]*>\r?\n?", "", txt, flags=re.I)
txt = re.sub(r"(<head[^>]*>)", "\\1\n    <meta charset=\"utf-8\">", txt, count=1, flags=re.I)

# 1. Replace default title and theme-color
txt = re.sub(r"<title>.*?</title>", "<title>指纹桌面</title>", txt, count=1, flags=re.S)
txt = re.sub(
    r"<meta\s+name=\"theme-color\"[^>]*>",
    "<meta name=\"theme-color\" content=\"#18181b\">",
    txt,
    count=1,
    flags=re.I,
)

# 2. Strip legacy noVNC icon links & inject crisp brand SVG favicon
txt = re.sub(
    r"[ \t]*<link\s+[^>]*href=\"app/images/icons/novnc[^\"]*\"[^>]*>\r?\n?",
    "",
    txt,
    flags=re.I,
)
txt = re.sub(
    r"[ \t]*<link\s+[^>]*id=\"fpFavicon\"[^>]*>\r?\n?",
    "",
    txt,
    flags=re.I,
)
favicon_tag = "    <link id=\"fpFavicon\" rel=\"icon\" type=\"image/svg+xml\" href=\"fp-favicon.svg?v=215\">\n"
txt = txt.replace("<title>指纹桌面</title>", "<title>指纹桌面</title>\n" + favicon_tag.rstrip("\n"), 1)

# 3. Inject modern UI stylesheet right after input.css
txt = re.sub(r"[ \t]*<link\s+[^>]*href=\"fp-ui\.css[^\"]*\"[^>]*>\r?\n?", "", txt, flags=re.I)
css_needle = "<link rel=\"stylesheet\" href=\"app/styles/input.css\">"
css_tag = "    <link rel=\"stylesheet\" href=\"fp-ui.css?v=215\">"
if css_needle in txt:
    txt = txt.replace(css_needle, css_needle + "\n" + css_tag, 1)
elif "</head>" in txt:
    txt = txt.replace("</head>", css_tag + "\n</head>", 1)

# 4. Inject idempotent modulepreload hints for core noVNC ES entry modules AFTER title & stylesheets
txt = re.sub(
    r"[ \t]*<link\s+[^>]*data-fp-preload=\"1\"[^>]*>\r?\n?",
    "",
    txt,
    flags=re.I,
)
preload_tags = []
novnc_root = p.parent
for rel_path in (
    "app/ui.js",
    "app/webutil.js",
    "app/localization.js",
    "core/rfb.js",
    "core/util/logging.js",
):
    if (novnc_root / rel_path).is_file():
        preload_tags.append(
            "    <link rel=\"modulepreload\" data-fp-preload=\"1\" href=\"" + rel_path + "\">"
        )
if preload_tags:
    preload_block = "\n".join(preload_tags)
    if css_tag in txt:
        txt = txt.replace(css_tag, css_tag + "\n" + preload_block, 1)
    elif "</head>" in txt:
        txt = txt.replace("</head>", preload_block + "\n</head>", 1)

# 5. Inject fp-sso.js module with version cache-buster
txt = re.sub(r"[ \t]*<script\s+[^>]*src=\"fp-sso\.js[^\"]*\"[^>]*></script>\r?\n?", "", txt, flags=re.I)
js_needle = "src=\"app/error-handler.js\"></script>"
js_tag = "    <script type=\"module\" src=\"fp-sso.js?v=215\"></script>"
if js_needle in txt:
    txt = txt.replace(js_needle, js_needle + "\n" + js_tag, 1)
elif "</head>" in txt:
    txt = txt.replace("</head>", js_tag + "\n</head>", 1)

p.write_text(txt, encoding="utf-8")
'
  fi
fi

# Configure Openbox (Alt+Ctrl+M opens Multi-Workspace Console) & tint2 bottom taskbar with clickable launcher pill
mkdir -p /root/.config/openbox /root/.config/tint2 /usr/share/themes/MinimalLight/openbox-3
cat << 'THEMEEOF' > /usr/share/themes/MinimalLight/openbox-3/themerc
border.width: 1
padding.width: 6
padding.height: 5
window.handle.width: 0
window.client.padding.width: 0
window.client.padding.height: 0

window.active.border.color: #d4d4d8
window.inactive.border.color: #e4e4e7

window.active.title.bg: flat solid
window.active.title.bg.color: #f7f7f8
window.active.title.separator.color: #e4e4e7
window.inactive.title.bg: flat solid
window.inactive.title.bg.color: #fafafa
window.inactive.title.separator.color: #f1f1f3

window.label.text.justify: left
window.active.label.bg: parentrelative
window.active.label.text.color: #09090b
window.inactive.label.bg: parentrelative
window.inactive.label.text.color: #71717a

window.active.button.unpressed.bg: parentrelative
window.active.button.unpressed.image.color: #52525b
window.active.button.hover.bg: flat solid
window.active.button.hover.bg.color: #e4e4e7
window.active.button.hover.image.color: #09090b
window.active.button.pressed.bg: flat solid
window.active.button.pressed.bg.color: #d4d4d8
window.active.button.pressed.image.color: #09090b
window.active.button.disabled.bg: parentrelative
window.active.button.disabled.image.color: #d4d4d8

window.inactive.button.unpressed.bg: parentrelative
window.inactive.button.unpressed.image.color: #a1a1aa
window.inactive.button.hover.bg: flat solid
window.inactive.button.hover.bg.color: #f4f4f5
window.inactive.button.hover.image.color: #3f3f46
window.inactive.button.pressed.bg: flat solid
window.inactive.button.pressed.bg.color: #e4e4e7
window.inactive.button.disabled.bg: parentrelative
window.inactive.button.disabled.image.color: #e4e4e7

menu.border.width: 1
menu.border.color: #e4e4e7
menu.items.bg: flat solid
menu.items.bg.color: #ffffff
menu.items.text.color: #18181b
menu.items.active.bg: flat solid
menu.items.active.bg.color: #f4f4f5
menu.items.active.text.color: #09090b
menu.title.bg: flat solid
menu.title.bg.color: #fafafa
menu.title.text.color: #71717a
THEMEEOF
cat << 'OBMENUEOF' > /root/.config/openbox/menu.xml
<?xml version="1.0" encoding="UTF-8"?>
<openbox_menu xmlns="http://openbox.org/3.4/menu">
  <menu id="root-menu" label="Openbox">
    <item label="浏览环境管理">
      <action name="Execute"><command>/usr/local/bin/open-fp-panel</command></action>
    </item>
    <separator/>
    <item label="Reconfigure Openbox">
      <action name="Reconfigure"/>
    </item>
  </menu>
</openbox_menu>
OBMENUEOF

cat << 'OBEOF' > /root/.config/openbox/rc.xml
<?xml version="1.0" encoding="UTF-8"?>
<openbox_config xmlns="http://openbox.org/3.4/rc" xmlns:xi="http://www.w3.org/2001/XInclude">
  <theme><name>MinimalLight</name></theme>
  <desktops><number>1</number></desktops>
  <focus><focusNew>no</focusNew></focus>
  <menu><file>menu.xml</file></menu>
  <keyboard>
    <keybind key="C-A-m">
      <action name="Execute"><command>/usr/local/bin/open-fp-panel</command></action>
    </keybind>
  </keyboard>
  <applications>
    <application class="*">
      <decor>yes</decor>
      <focus>no</focus>
    </application>
    <application class="fp-manager-ui">
      <decor>yes</decor>
      <maximized>no</maximized>
      <layer>above</layer>
      <size><width>1260</width><height>800</height></size>
      <position force="yes"><x>center</x><y>center</y></position>
      <focus>yes</focus>
    </application>
  </applications>
</openbox_config>
OBEOF

cat << 'T2EOF' > /root/.config/tint2/tint2rc
# Background 1: Light slate panel bar
rounded = 0
border_width = 1
border_sides = T
background_color = #fafafa 100
border_color = #e4e4e7 100

# Background 2: Workspace console button
rounded = 5
border_width = 1
border_sides = TBLR
background_color = #18181b 100
border_color = #18181b 100

# Background 3: Inactive taskbar window card
rounded = 6
border_width = 1
border_sides = TBLR
background_color = #f4f4f5 100
border_color = #e4e4e7 100

# Background 4: Active taskbar window card
rounded = 6
border_width = 1
border_sides = TBLR
background_color = #ffffff 100
border_color = #d4d4d8 100

panel_items = ETSC
panel_size = 100% 40
panel_margin = 0 0
panel_padding = 8 4 8
panel_background_id = 1
panel_position = bottom center horizontal
panel_layer = top
panel_monitor = all
strut_policy = follow_size

execp = new
execp_command = curl -sf --max-time 1 -K /run/fp-curl-internal.cfg http://127.0.0.1:9300/api/taskbar || echo " 浏览环境 "
execp_interval = 3
execp_continuous = 0
execp_has_icon = 0
execp_cache_icon = 0
execp_padding = 11 4
execp_background_id = 2
execp_font = Noto Sans CJK SC Bold 10
execp_font_color = #ffffff 100
execp_lclick_command = /usr/local/bin/open-fp-panel

taskbar_mode = single_desktop
taskbar_padding = 4 2 6
task_text = 1
task_icon = 1
task_maximum_size = 250 32
task_padding = 8 3 6
task_background_id = 3
task_active_background_id = 4
task_font = Noto Sans CJK SC 10
task_font_color = #475569 100
task_active_font_color = #0f172a 100
time1_format = %H:%M
time1_font = Liberation Sans Bold 10
clock_font_color = #1e293b 100
T2EOF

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
