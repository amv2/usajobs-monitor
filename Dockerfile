# usajobs-monitor in a container. Setup: docs/DOCKER.md.
#
#   docker build -t usajobs-monitor .
#   docker run --rm -it -v ./data:/data usajobs-monitor init --profile me
#   docker compose up -d        # with compose.yaml copied from compose.example.yaml
#
# The base image is pinned by digest; Dependabot proposes updates.
# Build with optional extras, e.g. --build-arg EXTRAS=mcp or EXTRAS=ai,mcp.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ARG EXTRAS=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Profiles live in /data/profiles, and each profile's reports beside it.
    USAJOBS_MONITOR_HOME=/data \
    # A container has no OS keychain; credentials come from environment variables.
    USAJOBS_KEYRING=0 \
    TZ=UTC

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install ".${EXTRAS:+[$EXTRAS]}" \
 && useradd --create-home --uid 1000 --user-group usajobs \
 && mkdir -p /data/profiles && chown -R usajobs:usajobs /data
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/entrypoint.sh

USER usajobs
VOLUME ["/data"]
WORKDIR /data
ENTRYPOINT ["entrypoint.sh"]
CMD ["--help"]
