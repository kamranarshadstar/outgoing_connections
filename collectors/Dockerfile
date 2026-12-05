# syntax=docker/dockerfile:1
# Sample Host/Edge Collector image. Run with `network_mode: host` so that
# /proc/net/* and conntrack reflect the host's connections (see compose profile
# "collector"). conntrack needs CAP_NET_ADMIN; proc/ss/stdin do not.
FROM python:3.12.8-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends conntrack iproute2 \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
ENV PYTHONUNBUFFERED=1
COPY collector.py /usr/local/bin/collector.py
USER 10001:10001
ENTRYPOINT ["python", "/usr/local/bin/collector.py"]
CMD ["--source", "proc"]
