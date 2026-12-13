FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

# gosu lets the container start as root only long enough to repair the
# bind-mounted ./data/browser_states ownership, then drop to pwuser.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        gosu xvfb x11vnc novnc \
    && rm -rf /var/lib/apt/lists/*

# Ubuntu's noVNC package builds the WebSocket URL as host + "/" + path,
# turning our absolute path into "//admin/...". Patch it to keep single
# slashes; newer noVNC releases already do this.
COPY patch_novnc.py /tmp/patch_novnc.py
RUN python3 /tmp/patch_novnc.py

WORKDIR /app
COPY requirements.txt .
# The Playwright noble image installs its own pip and currently removes the
# EXTERNALLY-MANAGED marker. `--ignore-installed` is required because the base
# image also ships Debian's typing_extensions without a pip RECORD file; pip
# would otherwise fail while trying to uninstall it. Fresh copies land in
# /usr/local and shadow the Debian ones.
RUN pip install --no-cache-dir --break-system-packages --ignore-installed \
    -r requirements.txt
COPY worker.py .
COPY entrypoint.sh /usr/local/bin/browser-worker-entrypoint.sh
RUN chmod +x /usr/local/bin/browser-worker-entrypoint.sh \
    && mkdir -p /app/data/browser_states \
    && chown -R pwuser:pwuser /app
ENV BROWSER_WORKER_DATA=/app/data/browser_states
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=5)"
ENTRYPOINT ["/usr/local/bin/browser-worker-entrypoint.sh"]
CMD ["uvicorn", "worker:app", "--host", "0.0.0.0", "--port", "8080"]
