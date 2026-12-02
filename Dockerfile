FROM python:3.12.16@sha256:cad37dd20c7cac861af9003af8796d03ea7a998ec1e3a664429740fc9d7d2691 AS runtime
LABEL org.opencontainers.image.licenses="MIT"

# Run as a fixed non-root user. Volumes and secret files on the host are owned
# by (or readable for) this UID/GID; see docs/operations.md before changing it.
# /data and /backups start owned by it so new named volumes are writable.
RUN groupadd --gid 10001 shirasu \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
       --shell /usr/sbin/nologin shirasu \
    && install -d -o 10001 -g 10001 -m 0750 /data /backups
ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY requirements/receiver.txt requirements/receiver.txt
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements/receiver.txt

COPY shirasu/ shirasu/
COPY LICENSE ./
COPY licenses/ licenses/
# Retain the small build inputs for digest-based release restoration: /app is
# the candidate's receiver package, which must be buildable as restored.
COPY Dockerfile .dockerignore ./
USER 10001:10001
CMD ["python", "-m", "shirasu"]

FROM runtime AS test
USER root
COPY requirements/test.txt requirements/test.txt
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements/test.txt
COPY tests/ tests/
COPY tools/ tools/
COPY image_service/examples/ image_service/examples/
# Tests run as the same non-root user as the deployment.
USER 10001:10001

# Keep the default deployment image free of test-only files and dependencies.
FROM runtime AS production
