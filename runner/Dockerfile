# The runner image: the worker (codecop-runner run) and each job's gateway (codecop-runner gateway).
# Build from the repository root:
#   docker build -f runner/Dockerfile -t codecop-runner:local .
FROM docker.io/library/python:3.12-slim

ARG DOCKER_CLI_VERSION=28.5.2
ARG TARGETARCH=amd64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# docker CLI only (the static client binary): the worker drives the host's daemon through the mounted socket
RUN set -eux; \
    apt-get update; apt-get install -y --no-install-recommends ca-certificates curl; \
    case "$TARGETARCH" in amd64) arch=x86_64 ;; arm64) arch=aarch64 ;; *) echo "unsupported $TARGETARCH"; exit 1 ;; esac; \
    curl -fsSL "https://download.docker.com/linux/static/stable/${arch}/docker-${DOCKER_CLI_VERSION}.tgz" \
      | tar -xz -C /usr/local/bin --strip-components=1 docker/docker; \
    apt-get purge -y curl; apt-get autoremove -y; rm -rf /var/lib/apt/lists/*; \
    docker --version

WORKDIR /opt/codecop-runner
COPY runner/pyproject.toml runner/LICENSE runner/
COPY runner/src runner/src
# The qopt-runner link: formerly qopt, and a compose override written before the rename may still say
# `command: [qopt-runner, run]`.
RUN pip install ./runner && rm -rf /opt/codecop-runner/runner \
    && ln -s codecop-runner /usr/local/bin/qopt-runner

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin codecop \
    && mkdir -p /var/lib/codecop-runner && chown 10001:10001 /var/lib/codecop-runner
ENV HOME=/var/lib/codecop-runner
USER 10001
ENTRYPOINT []
CMD ["codecop-runner", "run"]
