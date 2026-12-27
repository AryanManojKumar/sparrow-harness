# A room: the workshop in a container that holds one project
# (backend/src/sparrow/workshop/room.py). Built from the top of the repository:
#   docker build -f deploy/room/Dockerfile -t sparrow-room .
# Nothing secret goes in. deploy/room/Dockerfile.dockerignore says what does.
FROM node:22-bookworm-slim AS libraries
WORKDIR /srv/scaffold
COPY scaffold/package.json scaffold/pnpm-lock.yaml scaffold/pnpm-workspace.yaml ./
RUN npx -y pnpm@11.22.0 install --frozen-lockfile && rm -rf /root/.npm

FROM node:22-bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates procps ripgrep tini \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 1500 agent && useradd -u 1500 -g 1500 -M -d /nonexistent -s /usr/sbin/nologin agent \
 && groupadd -g 1501 history
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_LINK_MODE=copy UV_NO_CACHE=1 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv/backend
COPY backend/pyproject.toml backend/uv.lock backend/README.md ./
RUN uv sync --frozen --extra workshop --no-dev --no-install-project
# The headless shell only: the full browser is twice the size and never used.
RUN .venv/bin/playwright install --with-deps --only-shell chromium && rm -rf /var/lib/apt/lists/*
COPY backend/src src
RUN uv sync --frozen --extra workshop --no-dev
COPY --from=libraries /srv/scaffold /srv/scaffold
ENV WORKSHOP_DEPS=/srv/scaffold WORKSHOP_ROOT=/room WORKSHOP_NODE=/usr/local
RUN mkdir -m 755 /room
EXPOSE 8100
# tini clears away finished processes: a browser leaves some behind every time.
ENTRYPOINT ["tini", "--"]
CMD [".venv/bin/uvicorn", "--factory", "sparrow.workshop.app:create_app", "--host", "0.0.0.0", "--port", "8100"]
