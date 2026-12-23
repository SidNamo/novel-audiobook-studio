#!/usr/bin/env sh
# Start nts-worker with the container that fits WORKER_DEVICE (.env):
#   cpu            → CPU image
#   gpu / cuda:N   → GPU image (needs the NVIDIA Container Toolkit)
#   auto (default) → GPU image when this host has an NVIDIA GPU (the worker still falls back to the CPU inside it when
#                    VRAM is short), otherwise the CPU image; if the GPU container cannot start, the CPU image.
# Usage: ./start.sh [extra docker compose up options]      Stop: ./start.sh stop      Logs: ./start.sh logs
set -eu
cd "$(dirname "$0")"
[ -f .env ] || { echo "No .env – copy .env.example to .env and set NTS_SERVER_URL and WORKER_TOKEN."; exit 1; }
case "${1:-}" in
  stop) docker compose --profile gpu --profile cpu down; exit 0 ;;
  logs) docker compose --profile gpu --profile cpu logs -f; exit 0 ;;
esac
dev=$(sed -n 's/^WORKER_DEVICE=\([^ #]*\).*/\1/p' .env | tail -n 1 | tr 'A-Z' 'a-z')
dev=${dev:-auto}
has_gpu=no
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L 2>/dev/null | grep -q '^GPU'; then has_gpu=yes; fi
case "$dev" in
  cpu) profile=cpu ;;
  gpu|cuda|cuda:*) profile=gpu ;;
  *) if [ "$has_gpu" = yes ]; then profile=gpu; else profile=cpu; fi ;;
esac
other=cpu; [ "$profile" = cpu ] && other=gpu
echo "WORKER_DEVICE=$dev, NVIDIA GPU on this host: $has_gpu → starting the $profile image"
docker compose --profile "$other" stop >/dev/null 2>&1 || true
if ! docker compose --profile "$profile" up -d --build "$@"; then
  if [ "$profile" = gpu ] && [ "$dev" = auto ]; then
    echo "The GPU container could not start (NVIDIA Container Toolkit missing?). Falling back to the CPU image."
    docker compose --profile cpu up -d --build "$@"
  else
    exit 1
  fi
fi
docker compose --profile "$profile" ps
