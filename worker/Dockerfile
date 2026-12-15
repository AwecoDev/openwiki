# syntax=docker/dockerfile:1

FROM node:22-bookworm-slim AS node-builder

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 make g++ \
    && rm -rf /var/lib/apt/lists/* \
    && corepack enable

COPY package.json pnpm-lock.yaml tsconfig.json ./
RUN pnpm install --frozen-lockfile

COPY src ./src
RUN pnpm run build && pnpm prune --prod

FROM python:3.12-slim-bookworm AS runtime

ARG GH_VERSION=2.69.0

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" \
       | tar -xz -C /tmp \
    && install -m 0755 "/tmp/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh \
    && rm -rf "/tmp/gh_${GH_VERSION}_linux_amd64"

COPY --from=node-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv

COPY --from=node-builder /build/package.json /opt/openwiki/package.json
COPY --from=node-builder /build/dist /opt/openwiki/dist
COPY --from=node-builder /build/node_modules /opt/openwiki/node_modules

RUN chmod +x /opt/openwiki/dist/cli.js \
    && ln -sf /opt/openwiki/dist/cli.js /usr/local/bin/openwiki

WORKDIR /app/worker
COPY worker/pyproject.toml worker/repos.yml ./
COPY worker/openwiki_worker ./openwiki_worker

RUN uv sync --no-dev

RUN groupadd --gid 65532 worker \
    && useradd --uid 65532 --gid 65532 --home-dir /home/worker --create-home --shell /bin/bash worker \
    && chown -R 65532:65532 /home/worker /app/worker

USER 65532:65532

ENV HOME=/home/worker \
    PATH="/app/worker/.venv/bin:/usr/local/bin:/usr/bin:/bin" \
    OPENWIKI_PROVIDER=openai \
    OPENAI_BASE_URL=http://litellm.internal.ffcem.com:4000/v1 \
    OPENWIKI_SKIP_BEADS=1

RUN git config --global credential.https://github.com.helper '!/usr/local/bin/gh auth git-credential' \
    && git config --global user.name "openwiki-worker" \
    && git config --global user.email "openwiki-worker@flowersforcemeteries.com"

ENTRYPOINT ["python", "-m", "openwiki_worker.main"]
