FROM python:3.12-alpine
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
 && adduser -D -u 1000 nook && mkdir -p /data /config && chown 1000:1000 /data
WORKDIR /app
COPY app/ /app/
ENV NOOK_DATA=/data NOOK_CONFIG=/config/config.yaml NOOK_APPRISE_CONFIG=/config/apprise.txt \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000
# default listen port; NOOK_PORT changes it
EXPOSE 8088
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD wget -qO- "http://127.0.0.1:${NOOK_PORT:-8088}/healthz" >/dev/null || exit 1
CMD ["python", "server.py"]
