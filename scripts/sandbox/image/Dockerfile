# The VM boots this filesystem through nca-guest on the separate tools disk.
# docker build --platform linux/amd64 -t nca-sandbox scripts/sandbox/image
FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS node
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS ubuntu
RUN apt-get -o Acquire::Retries=3 update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates curl && \
    rm -rf /var/lib/apt/lists/*

# Mint 22 builds native Chromium for Ubuntu 24.04. Only download Chromium
# from its signed archive. The guest uses Ubuntu for all dependencies.
FROM ubuntu AS desktop
WORKDIR /downloads
RUN mirror=https://mirrors.edge.kernel.org/linuxmint-packages && \
    curl -fsSL --retry 3 "$mirror/pool/main/l/linuxmint-keyring/linuxmint-keyring_2022.06.21_all.deb" -o keyring.deb && \
    echo 'b71be690c543112ea7b65f43e9bbce9a3f17dd5cc784074858f0824154942a99  keyring.deb' | sha256sum -c - && \
    dpkg-deb -x keyring.deb archive && \
    echo "deb [signed-by=/downloads/archive/etc/apt/trusted.gpg.d/linuxmint-keyring.gpg] $mirror wilma upstream" >/etc/apt/sources.list && \
    rm /etc/apt/sources.list.d/ubuntu.sources && \
    apt-get -o Acquire::Retries=3 update && apt-get download chromium && \
    mv chromium_*.deb chromium.deb
RUN curl -fsSL --retry 3 https://codeload.github.com/novnc/noVNC/tar.gz/refs/tags/v1.6.0 -o novnc.tar.gz && \
    echo '5066103959ef4e9b10f37e5a148627360dd8414e4cf8a7db92bdbd022e728aaa  novnc.tar.gz' | sha256sum -c - && \
    tar -xzf novnc.tar.gz --strip-components=1 && mkdir /novnc && \
    mv LICENSE.txt app core vendor vnc.html defaults.json mandatory.json /novnc/

FROM ubuntu
LABEL org.opencontainers.image.source=https://github.com/nabedra/container-apps \
      org.opencontainers.image.description="Default Ubuntu desktop for Nabedra Container Apps sandboxes"
RUN --mount=type=bind,from=desktop,source=/downloads,target=/downloads \
    apt-get -o Acquire::Retries=3 update && \
    DEBIAN_FRONTEND=noninteractive DPKG_DEB_THREADS_MAX=2 apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        systemd systemd-sysv dbus dbus-x11 cron docker.io containerd iptables iproute2 iputils-ping kmod procps \
        build-essential git openssh-client rsync unzip zip wget jq less vim-tiny \
        python-is-python3 python3-pip python3-venv python3-pandas python3-matplotlib \
        tigervnc-standalone-server x11-xkb-utils x11-utils openbox xterm websockify xdotool imagemagick \
        fonts-liberation fonts-dejavu-core fonts-noto-color-emoji libasound2t64 /downloads/chromium.deb && \
    rm -rf /var/lib/apt/lists/* && \
    rm -f /usr/sbin/policy-rc.d /etc/machine-id /var/lib/dbus/machine-id /var/lib/systemd/random-seed && \
    ln -s /etc/machine-id /var/lib/dbus/machine-id && \
    useradd --create-home --shell /bin/bash dev
COPY --from=node /usr/local/bin/node /usr/local/bin/
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY --from=desktop /novnc /usr/share/novnc
COPY *.service /etc/systemd/system/
COPY --chmod=755 nca-browser /usr/local/bin/
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx && \
    systemctl enable cron docker containerd nca-display nca-desktop nca-screen
# Matplotlib lists every font on its first import. On a slow machine that takes
# over 5 seconds and prints a notice into the user's first result. Ship the list.
# apt drops it when a package changes the fonts, and the next import renews it.
COPY apt-fonts.conf /etc/apt/apt.conf.d/90matplotlib-fonts
RUN python3 -c 'import matplotlib.font_manager' && test -s /root/.cache/matplotlib/fontlist-v*.json
CMD ["/sbin/init"]
