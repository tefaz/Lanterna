#!/usr/bin/env bash
# One-time setup: creates .venv and installs everything.
#
#   ./setup.sh           auto-detects the GPU (AMD ROCm / NVIDIA CUDA / CPU only)
#   ./setup.sh --no-ai   skip the local AI parts (no page art, no offline translation)
#
# Override the PyTorch wheel index with TORCH_INDEX=..., e.g.
#   TORCH_INDEX=https://download.pytorch.org/whl/rocm7.2 ./setup.sh
set -euo pipefail
cd "$(dirname "$0")"

PY=""
for c in python3.12 python3.13 python3.11 python3; do
  if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "Python 3.11+ is required"; exit 1; }
echo "==> Using $($PY --version)"

[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

if [ "${1:-}" = "--no-ai" ]; then
  echo "==> Skipping local AI (page art disabled unless you point it at an A1111/Forge server)."
  exit 0
fi

if [ -z "${TORCH_INDEX:-}" ]; then
  if command -v rocm-smi >/dev/null 2>&1 || [ -e /dev/kfd ]; then
    TORCH_INDEX=https://download.pytorch.org/whl/rocm10.0
    echo "==> AMD GPU detected (ROCm)"
  elif command -v nvidia-smi >/dev/null 2>&1; then
    TORCH_INDEX=https://download.pytorch.org/whl/cu130
    echo "==> NVIDIA GPU detected (CUDA)"
  else
    TORCH_INDEX=https://download.pytorch.org/whl/cpu
    echo "==> No GPU detected: CPU build (page art will be slow; SD-Turbo is used)"
  fi
fi

if ! .venv/bin/python -c "import torch" >/dev/null 2>&1; then
  echo "==> Installing PyTorch from $TORCH_INDEX (several GB)"
  .venv/bin/pip install torch --index-url "$TORCH_INDEX"
fi
.venv/bin/pip install -r requirements-ai.txt

.venv/bin/python - <<'EOF'
import torch
ok = torch.cuda.is_available()
print("==> PyTorch", torch.__version__, "GPU:", torch.cuda.get_device_name(0) if ok else "none (CPU)")
EOF
echo "==> Done. Start with ./run.sh"
