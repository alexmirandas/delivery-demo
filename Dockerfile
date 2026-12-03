# Build with the release tool, not by hand, so every image carries its identity:
#   python3 deploy/release.py build --version 1.0.0
#
# BASE_IMAGE is overridable only so the image can be built where Docker Hub is
# unreachable; production builds should pin the default by digest
# (docker.io/library/python:3.12-slim@sha256:...).
ARG BASE_IMAGE=docker.io/library/python:3.12-slim
FROM ${BASE_IMAGE}

ARG APP_VERSION=0.0.0-dev
ARG GIT_SHA=unknown
ARG BUILD_DATE=unknown
ARG SOURCE_URL=unknown

# Standard OCI labels: `docker inspect` answers "what exactly is this image?"
LABEL org.opencontainers.image.title="delivery-demo" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="${SOURCE_URL}"

# Release identity is baked in (not runtime config), so it cannot drift from
# the code inside the image. No secrets are ever passed as build args.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_VERSION=${APP_VERSION} \
    GIT_SHA=${GIT_SHA} \
    BUILD_DATE=${BUILD_DATE} \
    PORT=8080

WORKDIR /app
COPY --chown=10001:10001 app/ /app/app/

# Numeric non-root user: works without useradd and satisfies runAsNonRoot checks.
USER 10001:10001
EXPOSE 8080

# Liveness only. Readiness is checked by the deployment verifier, because a
# container that is "healthy" is not the same as a release that is good.
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/live', timeout=2)"]

CMD ["python", "-m", "app.server"]
