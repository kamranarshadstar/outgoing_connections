# syntax=docker/dockerfile:1
# Build context: ./services (so the shared routing_common package is available)

# ---- build stage: resolve wheels into an isolated virtualenv ---------------
FROM python:3.12.8-slim-bookworm AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY web_ui/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt
COPY common /tmp/common
RUN pip install /tmp/common

# ---- runtime stage: no build tooling, non-root --------------------------
FROM python:3.12.8-slim-bookworm
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SERVICE_NAME=web-ui
RUN mkdir -m 1777 /control \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY web_ui/app.py /app/
COPY web_ui/templates /app/templates
COPY web_ui/static /app/static
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-server-header"]
