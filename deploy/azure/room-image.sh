#!/usr/bin/env bash
# Builds the room image and stores it. Runs ON the server, as root, started by
# setup.sh: the image is 3 GB, too much for a home connection, and a student
# subscription may not use Azure's own image builder.
#
#   room-image.sh <image> <folder with the source>
#
# The registry's password is /run/room-image/login (memory only, good for three
# hours). The outcome is one word in /run/room-image/result.
set -uo pipefail
IMAGE="$1" SOURCE="$2" RUN=/run/room-image
export DEBIAN_FRONTEND=noninteractive DOCKER_CONFIG="$RUN/docker" DOCKER_BUILDKIT=1 HOME=/root

finish() {
  # Nothing of it stays: no login, no source, no 10 GB of layers, no Docker running.
  rm -rf "$RUN/docker" "$RUN/login" "$SOURCE"
  docker system prune -af >/dev/null 2>&1
  docker builder prune -af >/dev/null 2>&1
  systemctl disable -q --now docker.service docker.socket containerd.service 2>/dev/null
  rm -rf "$RUN/docker"            # the commands above make it again, empty
  echo "$1" > "$RUN/result"
}
work() {
  command -v docker >/dev/null && docker buildx version >/dev/null 2>&1 \
    || { apt-get update -q && apt-get install -y -q docker.io docker-buildx; } || return 1
  systemctl start docker || return 1
  docker login "${IMAGE%%/*}" -u 00000000-0000-0000-0000-000000000000 --password-stdin < "$RUN/login" || return 1
  rm -f "$RUN/login"
  docker build --progress plain -f "$SOURCE/deploy/room/Dockerfile" -t "$IMAGE" "$SOURCE" || return 1
  docker push -q "$IMAGE"
}
if work; then finish done; else finish failed; fi
