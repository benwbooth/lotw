#!/usr/bin/env bash
# Persistent ROCm container for GPU INFERENCE (build the env once, exec many
# times). Training uses run_gpu.sh; this is for driving the trained policy fast.
#   bash agent/gpu_shell.sh start                 # start + build env (once)
#   bash agent/gpu_shell.sh run agent/foo.py      # exec a python script on GPU
#   bash agent/gpu_shell.sh exec '<bash>'         # exec arbitrary bash
#   bash agent/gpu_shell.sh stop
set -euo pipefail
IMAGE="${IMAGE:-rocm/pytorch:latest}"
NAME="${NAME:-lotw-gpu}"
running() { docker ps --format '{{.Names}}' | grep -qx "$NAME"; }

start() {
  running && { echo "$NAME already running"; return; }
  docker rm -f "$NAME" 2>/dev/null || true
  docker run -d --name "$NAME" \
    --device=/dev/kfd --device=/dev/dri --group-add video \
    --security-opt seccomp=unconfined --shm-size 8G \
    -v "$PWD":/lotw -w /lotw "$IMAGE" sleep infinity
  echo "=== building lotw_env in $NAME (once) ==="
  docker exec "$NAME" bash -lc '
    set -e
    command -v cargo >/dev/null 2>&1 || { curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal; }
    . "$HOME/.cargo/env"
    pip install -q --no-input maturin gymnasium numpy opencv-python-headless
    export CARGO_TARGET_DIR=/tmp/lotw-target
    maturin build --release --interpreter python3 -m lotw-env/Cargo.toml
    pip install -q --force-reinstall --no-deps "$CARGO_TARGET_DIR"/wheels/lotw_env-*.whl
    python -c "import torch,lotw_env; print(\"torch\",torch.__version__,\"ROCm:\",torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else \"\")"
  '
}
case "${1:-}" in
  start) start ;;
  run)   running || start; shift; docker exec "$NAME" bash -lc ". \$HOME/.cargo/env 2>/dev/null; python -u $*" ;;
  exec)  running || start; shift; docker exec "$NAME" bash -lc ". \$HOME/.cargo/env 2>/dev/null; $*" ;;
  stop)  docker rm -f "$NAME" 2>/dev/null || true ;;
  *) echo "usage: $0 {start|run <script.py>|exec '<bash>'|stop}"; exit 1 ;;
esac
