FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    BOT_BASE_DIR=/data \
    LIBRARY_ROOT=/library \
    PATH="/opt/venv/bin:$PATH"

# No samba package: Pulse uses the host's existing Samba server and
# never creates a second one. procps provides pgrep for entrypoint.
# mkvtoolnix provides mkvmerge/mkvpropedit for cleaning MKV
# container/track titles on completion (pulse/mkvmeta.py).
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 \
        python3-venv \
        python3-pip \
        aria2 \
        mkvtoolnix \
        ca-certificates \
        tini \
        cifs-utils \
        procps \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -U pip \
    && pip install --no-cache-dir -r /app/requirements.txt

COPY pulse /app/pulse
COPY static /app/static
COPY bot.py web.py entrypoint.sh VERSION /app/
RUN chmod +x /app/entrypoint.sh \
    && mkdir -p /data /library

VOLUME ["/data", "/library"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=4)"

ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
