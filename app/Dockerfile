FROM python:3.15-alpine

# ffmpeg: convert (FLAC -> Opus 256), previews, spectrum · chromaprint: fpcalc (fingerprints)
# nodejs: JS challenges for yt-dlp (YouTube; deno is left out, its bundled libraries carry known vulnerabilities)
# tzdata: local time in the UI
ARG UID=1000
ARG GID=1000
RUN apk upgrade --no-cache \
  && apk add --no-cache ffmpeg chromaprint nodejs tzdata \
  && chmod -R a+rX /bin /sbin /lib /usr/bin /usr/sbin /usr/lib /usr/share \
  && addgroup -g "$GID" saugstube && adduser -u "$UID" -G saugstube -H -D -s /sbin/nologin saugstube

WORKDIR /app
COPY requirements.txt .
# umask + chmod: packages must be readable for any runtime user (compose may set another "user:")
RUN umask 0022 && pip install --no-cache-dir --upgrade pip setuptools && pip install --no-cache-dir -r requirements.txt \
  && chmod -R a+rX /usr/local/lib/python3.13/site-packages
COPY saugstube ./saugstube
RUN chmod -R a+rX /app && find /app -name __pycache__ -prune -exec rm -rf {} + \
  && mkdir -p /data && chown "$UID:$GID" /data
VOLUME /data

# yt-dlp is not part of the image: it lives in /data/venv and is updated at start and daily (saugstube/tools.py)
USER ${UID}:${GID}
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=UTC
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"
# No proxy headers in uvicorn: saugstube/proxy.py handles X-Forwarded-* itself, only for the reverse proxy (TRUSTED_PROXIES)
# Open event connections (/events, SSE) never end by themselves: wait at most 3 s for them on shutdown
CMD ["uvicorn", "saugstube.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers", "--timeout-graceful-shutdown", "3"]
