# Stage 1: Build matching xrdp v0.10.6.1 + xorgxrdp with native libx264 H.264 [MS-RDPEGFX]
FROM debian:trixie-slim AS xrdp-builder
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl tar gzip build-essential pkgconf autoconf automake libtool nasm \
    libssl-dev libpam0g-dev libx11-dev libxfixes-dev libxrandr-dev \
    xserver-xorg-dev libgbm-dev libdrm-dev libgl-dev libepoxy-dev \
    libx264-dev libturbojpeg0-dev libopus-dev \
    && cd /tmp \
    && curl -fsSL --retry 3 https://github.com/neutrinolabs/xrdp/releases/download/v0.10.6.1/xrdp-0.10.6.1.tar.gz | tar -xz \
    && cd xrdp-0.10.6.1 \
    && CFLAGS="-O3" ./configure \
       --prefix=/usr \
       --sysconfdir=/etc \
       --localstatedir=/var \
       --with-socketdir=/run/xrdp/sockdir \
       --enable-x264 \
       --enable-tjpeg \
       --enable-opus \
       --enable-pam \
       --enable-pam-config=debian \
       --enable-vsock \
       --enable-ipv6 \
    && make -j"$(nproc)" \
    && make install \
    && make DESTDIR=/tmp/xrdp-install install \
    && cd /tmp \
    && curl -fsSL --retry 3 "https://github.com/neutrinolabs/xorgxrdp/releases/download/v0.10.5/xorgxrdp-0.10.5.tar.gz" | tar -xz \
    && cd xorgxrdp-* \
    && CFLAGS="-O3" ./configure --prefix=/usr --sysconfdir=/etc --localstatedir=/var \
    && make -j"$(nproc)" \
    && make DESTDIR=/tmp/xrdp-install install

# Stage 2: Runtime image (Steps 1-8 cached!)
FROM debian:trixie-slim
ARG FP_BROWSER_ENGINE=apostate-chromium
ARG FP_URL=https://github.com/heretic-tech/apostate/releases/download/v0.5.1/apostate-155.0.8059.31-linux-x64.tar.zst
ARG FP_SHA256=351955271b7ba1aed314bf14c2d64f6bd59bfdcb5c4a1541c9c921c570ff97bb
ENV DEBIAN_FRONTEND=noninteractive
ENV FP_BROWSER_ENGINE=${FP_BROWSER_ENGINE}

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl xz-utils zstd openssl \
    xrdp xserver-xorg-core xorgxrdp \
    libx264-164 libturbojpeg0 libopus0 libpam0g \
    tigervnc-scraping-server tigervnc-common tigervnc-tools novnc python3-websockify \
    x11-utils x11-xserver-utils xauth dbus-x11 \
    openbox tint2 xdotool xclip xsel \
    libnss3 libxss1 libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcups2t64 libdrm2 \
    libgbm1 libgl1 libgl1-mesa-dri libegl1 libgles2 libvulkan1 \
    libpango-1.0-0 libcairo2 libxcomposite1 libxdamage1 libxrandr2 \
    libxkbcommon0 libgtk-3-0t64 \
    fonts-liberation fonts-dejavu-core fonts-cantarell \
    fonts-crosextra-carlito fonts-crosextra-caladea \
    fonts-open-sans fonts-inter fonts-inconsolata \
    fonts-noto-cjk fonts-noto-color-emoji \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux \
    && mkdir -p /opt/fp-chromium && cd /opt/fp-chromium \
    && curl -sfL --retry 3 -o fp.archive "$FP_URL" \
    && if [ -n "$FP_SHA256" ]; then echo "${FP_SHA256}  fp.archive" | sha256sum -c -; fi \
    && case "$FP_URL" in \
         *.tar.zst|*.tzst) tar --zstd -xf fp.archive --strip-components=1 ;; \
         *.tar.xz|*.txz)   tar -xJf fp.archive --strip-components=1 ;; \
         *.tar.gz|*.tgz)   tar -xzf fp.archive --strip-components=1 ;; \
         *)                tar -xf fp.archive --strip-components=1 ;; \
       esac \
    && rm -rf fp.archive /opt/fp-chromium/WidevineCdm \
    && test -x /opt/fp-chromium/chrome \
    && useradd -m -s /bin/sh fpbrowser

COPY --from=xrdp-builder /tmp/xrdp-install/ /
RUN rm -f /etc/xrdp/cert.pem /etc/xrdp/key.pem && ldconfig

ARG SING_BOX_VERSION=1.14.4
ARG SING_BOX_SHA256=699a1b510aa4396b2176d32d1181920399ebf1e267835da6f3b598d0f7c24968
RUN set -eux \
    && test "$(uname -m)" = "x86_64" \
    && curl -fsSL --retry 3 -o /tmp/sing-box.tar.gz \
       "https://github.com/SagerNet/sing-box/releases/download/v${SING_BOX_VERSION}/sing-box-${SING_BOX_VERSION}-linux-amd64.tar.gz" \
    && echo "${SING_BOX_SHA256}  /tmp/sing-box.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/sing-box.tar.gz -C /usr/local/bin --strip-components=1 "sing-box-${SING_BOX_VERSION}-linux-amd64/sing-box" \
    && chown root:root /usr/local/bin/sing-box \
    && chmod 0755 /usr/local/bin/sing-box \
    && rm -f /tmp/sing-box.tar.gz \
    && /usr/local/bin/sing-box version

RUN apt-get update && apt-get install -y --no-install-recommends locales \
    && printf '%s\n' \
       'en_US.UTF-8 UTF-8' \
       'en_GB.UTF-8 UTF-8' \
       'zh_CN.UTF-8 UTF-8' \
       'zh_TW.UTF-8 UTF-8' \
       'zh_HK.UTF-8 UTF-8' \
       'ja_JP.UTF-8 UTF-8' \
       'ko_KR.UTF-8 UTF-8' \
       'de_DE.UTF-8 UTF-8' \
       'fr_FR.UTF-8 UTF-8' \
       'es_ES.UTF-8 UTF-8' \
       'pt_BR.UTF-8 UTF-8' \
       'ru_RU.UTF-8 UTF-8' \
       >> /etc/locale.gen \
    && locale-gen \
    && rm -rf /var/lib/apt/lists/*

ARG XRAY_VERSION=26.11.9
ARG XRAY_SHA256=b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82
RUN set -eux \
    && test "$(uname -m)" = "x86_64" \
    && curl -fsSL --retry 3 -o /tmp/xray.zip \
       "https://github.com/XTLS/Xray-core/releases/download/v${XRAY_VERSION}/Xray-linux-64.zip" \
    && echo "${XRAY_SHA256}  /tmp/xray.zip" | sha256sum -c - \
    && python3 -c "import zipfile; z = zipfile.ZipFile('/tmp/xray.zip'); open('/usr/local/bin/xray', 'wb').write(z.read('xray')); z.close()" \
    && chown root:root /usr/local/bin/xray \
    && chmod 0755 /usr/local/bin/xray \
    && rm -f /tmp/xray.zip \
    && /usr/local/bin/xray version

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY fp_manager.py /usr/local/bin/fp_manager.py
COPY fp_manager_pkg /usr/local/bin/fp_manager_pkg
COPY fp_decor.py /usr/local/bin/fp_decor.py
COPY novnc_assets /opt/fp-assets/novnc
COPY desktop_assets /opt/fp-assets/desktop
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/fp_manager.py /usr/local/bin/fp_decor.py /opt/fp-assets/novnc/patch_vnc_html.py
EXPOSE 3389 6080 9222 9224 9300
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
