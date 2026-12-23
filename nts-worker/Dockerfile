# nts-worker – Qwen3-TTS worker for the nts server (S6 VoiceDesign, S8 VoiceClone), multi-architecture
# (linux/amd64, linux/arm64). TORCH_INDEX_URL picks the PyTorch build:
#   CUDA : https://download.pytorch.org/whl/cu128 (default; NVIDIA driver >= 570, also runs on the CPU) -> profile gpu
#          https://download.pytorch.org/whl/cu126 (amd64 only, NVIDIA driver >= 560)
#   CPU  : https://download.pytorch.org/whl/cpu   (smaller, no GPU)                                     -> profile cpu
FROM python:3.12-slim-bookworm

ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cu128
ARG TORCH_VERSION=2.7.1
ARG TORCHAUDIO_VERSION=2.7.1

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DATA_DIR=/data HF_HOME=/data/models/hf
# sox: qwen-tts' 25Hz tokenizer module; libsndfile1: soundfile backend
RUN apt-get update \
 && apt-get install -y --no-install-recommends sox libsndfile1 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
RUN pip install --index-url "${TORCH_INDEX_URL}" "torch==${TORCH_VERSION}" "torchaudio==${TORCHAUDIO_VERSION}"
COPY requirements.txt ./
RUN pip install -r requirements.txt \
 && python -c "import torch, qwen_tts; print('torch', torch.__version__, 'cuda build', torch.version.cuda)"
COPY nts_worker ./nts_worker
STOPSIGNAL SIGTERM
CMD ["python", "-m", "nts_worker"]
