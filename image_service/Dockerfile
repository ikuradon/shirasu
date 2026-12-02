# Build using the isolated directory produced by tools.release.prepare_image_service.
FROM python:3.12.16@sha256:cad37dd20c7cac861af9003af8796d03ea7a998ec1e3a664429740fc9d7d2691
LABEL org.opencontainers.image.licenses="MIT"
# Run as a fixed non-root user. The service writes only caches, all under /tmp
# (matplotlib: MPLCONFIGDIR, the directory render.py sets; fontconfig:
# XDG_CACHE_HOME), so it runs with a read-only root filesystem and a /tmp tmpfs.
RUN groupadd --gid 10001 shirasu \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
       --shell /usr/sbin/nologin shirasu
ENV PYTHONDONTWRITEBYTECODE=1 MPLCONFIGDIR=/tmp/shirasu-matplotlib-v1 XDG_CACHE_HOME=/tmp/.cache
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY . .
USER 10001:10001
CMD ["python", "-m", "image_service", "--serve"]
