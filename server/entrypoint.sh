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
rm -f /profile/SingletonLock /profile/SingletonCookie /profile/SingletonSocket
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

# Start system & session D-Bus cleanly
dbus-daemon --system --fork >/dev/null 2>&1 || true
eval "$(dbus-launch --sh-syntax)" >/dev/null 2>&1 || true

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
unset ADMIN_PASSWORD MANAGER_INTERNAL_TOKEN CDP_TOKEN VNC_PASSWORD VNC_PW RDP_PASSWORD
nohup /opt/fp-chromium/chrome \
  --no-sandbox \
  --test-type \
  --fingerprint=100000 \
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
unset RDP_PASSWORD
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

# Configure noVNC index.html with lower transport quality/higher compression for low WAN bandwidth
cat << 'NVEOF' > /usr/share/novnc/index.html
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Shared Browser</title>
<script>
try {
  localStorage.removeItem("resize");
  localStorage.removeItem("noVNC_setting_password");
  localStorage.setItem("noVNC_setting_resize", "remote");
  localStorage.setItem("noVNC_setting_clip", "false");
} catch (e) {}
window.location.replace("vnc.html?autoconnect=true&resize=remote&reconnect=true&reconnect_delay=1000&quality=4&compression=6");
</script>
</head>
<body></body>
</html>
NVEOF

# Configure seamless in-memory VncAuth SSO handoff (never writes password to URL or Web Storage)
if [ -d /usr/share/novnc ]; then
  cat << 'FPSSOEOF' > /usr/share/novnc/fp-sso.js
import UI from "./app/ui.js";

const origCredentials = UI.credentials;
const origConnectFinished = UI.connectFinished;
const origDisconnectFinished = UI.disconnectFinished;
const origSecurityFailed = UI.securityFailed;

let ssoAttemptedRfb = null;
let ssoFailedOnce = false;

function clearSsoRfbCreds(rfb) {
    try {
        if (rfb && typeof rfb === "object" && "_rfbCredentials" in rfb) {
            rfb._rfbCredentials = {};
        }
    } catch (_) {}
    if (rfb && rfb === ssoAttemptedRfb) {
        UI.reconnectPassword = null;
    }
}

async function fetchSsoVncPassword() {
    try {
        const sessRes = await fetch("/panel/api/auth/session", {
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            headers: { "Accept": "application/json" }
        });
        if (!sessRes.ok) {
            return null;
        }
        const sessData = await sessRes.json().catch(() => null);
        const csrf = sessData && typeof sessData.csrf_token === "string"
            ? sessData.csrf_token
            : "";
        if (!csrf) {
            return null;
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
            body: "{}"
        });
        if (!credRes.ok) {
            return null;
        }
        const credData = await credRes.json().catch(() => null);
        if (credData && credData.ok && typeof credData.password === "string" && credData.password.length > 0) {
            return credData.password;
        }
    } catch (_) {}
    return null;
}

UI.credentials = async function fpSsoCredentials(e) {
    const activeRfb = UI.rfb;
    const types = (e && e.detail && Array.isArray(e.detail.types)) ? e.detail.types : [];
    const wantsPasswordOnly = types.includes("password") && !types.includes("username");

    if (!activeRfb || !wantsPasswordOnly || ssoFailedOnce || ssoAttemptedRfb === activeRfb) {
        return origCredentials.call(UI, e);
    }

    ssoAttemptedRfb = activeRfb;
    let pw = await fetchSsoVncPassword();
    if (pw && UI.rfb === activeRfb) {
        try {
            activeRfb.sendCredentials({ password: pw });
            UI.reconnectPassword = null;
        } catch (_) {
            pw = null;
            return origCredentials.call(UI, e);
        }
        pw = null;
        return;
    }
    pw = null;
    if (UI.rfb === activeRfb) {
        return origCredentials.call(UI, e);
    }
};

UI.connectFinished = function fpSsoConnectFinished(e) {
    ssoFailedOnce = false;
    clearSsoRfbCreds(UI.rfb);
    return origConnectFinished.call(UI, e);
};

UI.securityFailed = function fpSsoSecurityFailed(e) {
    if (UI.rfb && UI.rfb === ssoAttemptedRfb) {
        ssoFailedOnce = true;
    }
    clearSsoRfbCreds(UI.rfb);
    return origSecurityFailed.call(UI, e);
};

UI.disconnectFinished = function fpSsoDisconnectFinished(e) {
    clearSsoRfbCreds(UI.rfb);
    return origDisconnectFinished.call(UI, e);
};
FPSSOEOF
  chmod 644 /usr/share/novnc/fp-sso.js
  if [ -f /usr/share/novnc/vnc.html ] && ! grep -q 'src="fp-sso.js"' /usr/share/novnc/vnc.html; then
    python3 -c '
from pathlib import Path
p = Path("/usr/share/novnc/vnc.html")
txt = p.read_text(encoding="utf-8")
needle = "src=\"app/error-handler.js\"></script>"
inject = needle + "\n    <script type=\"module\" src=\"fp-sso.js\"></script>"
if needle in txt:
    txt = txt.replace(needle, inject, 1)
elif "</head>" in txt:
    txt = txt.replace("</head>", "    <script type=\"module\" src=\"fp-sso.js\"></script>\n</head>", 1)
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
      <maximized>yes</maximized>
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
env -u VNC_PASSWORD -u VNC_PW XRDP_START_WIDTH="$SCREEN_W" XRDP_START_HEIGHT="$SCREEN_H" XRDP_SOCKET_PATH=/run/xrdp/sockdir \
  /usr/lib/xorg/Xorg :99 -config xrdp/xorg.conf -noreset -nolisten tcp -dpi 96 -dpms -s 0 -logfile /tmp/xorg.log >/tmp/xorg.out 2>&1 &
XORG_PID=$!

i=0
while [ ! -S /run/xrdp/sockdir/xrdp_display_99 ] && [ $i -lt 40 ]; do sleep 0.25; i=$((i+1)); done
kill -0 $XORG_PID 2>/dev/null || { echo "Xorg failed"; cat /tmp/xorg.log; exit 1; }

export DISPLAY=:99
xset s off -dpms 2>/dev/null || true
env -u VNC_PASSWORD -u VNC_PW -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN openbox >/tmp/openbox.log 2>&1 &
env -u VNC_PASSWORD -u VNC_PW -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN tint2 -c /root/.config/tint2/tint2rc >/tmp/tint2.log 2>&1 &

# 2. Start xrdp + xrdp-sesman + xrdp-chansrv (Native H.264 EGFX RDP on 3389 + 0ms clipboard)
env -u VNC_PASSWORD -u VNC_PW -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN DISPLAY=:99 XRDP_SOCKET_PATH=/run/xrdp/sockdir /usr/sbin/xrdp-chansrv >/tmp/chansrv.log 2>&1 &
sleep 0.3
chmod -R 777 /run/xrdp/sockdir 2>/dev/null || true
env -u VNC_PASSWORD -u VNC_PW -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN /usr/sbin/xrdp-sesman >/tmp/sesman.log 2>&1
env -u VNC_PASSWORD -u VNC_PW -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN /usr/sbin/xrdp >/tmp/xrdp-daemon.log 2>&1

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
  chmod 600 /tmp/.vncpasswd
  (
    umask 077
    printf '%s' "$VNC_PASSWORD" > /run/fp-vnc.secret
  )
  chmod 600 /run/fp-vnc.secret
  unset VNC_PASSWORD VNC_PW
  env -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN vncconfig -display :99 -nowin >/tmp/vncconfig.log 2>&1 &
  env -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN x0tigervncserver -display :99 -localhost yes -rfbport 5900 -SecurityTypes VncAuth -PasswordFile /tmp/.vncpasswd -AlwaysShared=1 -AcceptSetDesktopSize=1 -FrameRate=15 >/tmp/x0vnc.log 2>&1 &
  env -u ADMIN_PASSWORD -u MANAGER_INTERNAL_TOKEN -u CDP_TOKEN websockify --web /usr/share/novnc 6080 127.0.0.1:5900 >/tmp/novnc.log 2>&1 &
else
  unset VNC_PASSWORD VNC_PW
fi

sleep 0.4

# 4. Run multi-workspace browser manager & proxy relay as PID 1 (container survives closing Chrome windows!)
exec python3 /usr/local/bin/fp_manager.py
