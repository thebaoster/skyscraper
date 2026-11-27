# Skyscraper + web UI for Unraid. Build context: repository root.
#   docker build -f unraid/Dockerfile -t skyscraper .

# ---- build Skyscraper from this repository's source ----
FROM ubuntu:24.04 AS build
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential qmake6 qt6-base-dev qt6-base-dev-tools libqt6sql6-sqlite \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY . .
RUN qmake6 PREFIX=/usr/local \
 && make -j"$(nproc)" \
 && make install \
 && /usr/local/bin/Skyscraper --version
# Runtime packages = whatever owns the libraries the binary links against.
RUN ldd /usr/local/bin/Skyscraper | awk '/=> \//{print $3}' | xargs -r readlink -f \
    | xargs -r dpkg -S 2>/dev/null | cut -d: -f1 | sort -u > /runtime-packages.txt \
 && cat /runtime-packages.txt

# ---- runtime ----
FROM ubuntu:24.04
ARG DEBIAN_FRONTEND=noninteractive
COPY --from=build /runtime-packages.txt /tmp/runtime-packages.txt
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      $(cat /tmp/runtime-packages.txt) libqt6sql6-sqlite qt6-qpa-plugins \
      python3 python3-venv ca-certificates tzdata p7zip-full \
 && rm -rf /var/lib/apt/lists/* /tmp/runtime-packages.txt
COPY --from=build /usr/local/bin/Skyscraper /usr/local/bin/Skyscraper
COPY --from=build /usr/local/etc/skyscraper /usr/local/etc/skyscraper

COPY unraid/webui/requirements.txt /opt/webui/requirements.txt
RUN python3 -m venv /opt/webui/venv \
 && /opt/webui/venv/bin/pip install --no-cache-dir -r /opt/webui/requirements.txt
COPY unraid/webui/ /opt/webui/
COPY unraid/entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh && Skyscraper --version

ENV HOME=/config ROMS_DIR=/roms MEDIA_DIR=/media WEBUI_PORT=8097 QT_QPA_PLATFORM=offscreen \
    PUID=99 PGID=100 TZ=UTC
EXPOSE 8097
VOLUME ["/config"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('WEBUI_PORT','8097'), timeout=4)"
ENTRYPOINT ["/entrypoint.sh"]
