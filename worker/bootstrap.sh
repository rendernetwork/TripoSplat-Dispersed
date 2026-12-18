#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
export PATH="/opt/conda/bin:$PATH"
export HF_HUB_DISABLE_IMPLICIT_TOKEN=1
trap 'printf "%s\n" "$?" > bootstrap.exit.tmp; mv bootstrap.exit.tmp bootstrap.exit' EXIT

printf 'Checking the GPU and storage\n'
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
python - <<'PY'
import shutil
import torch
assert torch.cuda.is_available(), "CUDA unavailable"
assert shutil.disk_usage(".").free > 8 * 1024 ** 3, "Less than 8 GiB free"
PY
printf 'Unpacking the verified TripoSplat bundle\n'
tar -xzf inputs.tar.gz
printf 'Preparing the Python environment\n'
python -m venv --system-site-packages .venv
.venv/bin/python -m pip install numpy==1.26.4 safetensors==0.8.0 pillow==12.3.0 tqdm==4.67.1 huggingface_hub==2.1.1 plyfile==1.1.3
printf 'Fetching the pinned model weights\n'
.venv/bin/python -u download_tripo.py
printf 'Starting the TripoSplat T2 batch\n'
.venv/bin/python -u run_parallel.py
