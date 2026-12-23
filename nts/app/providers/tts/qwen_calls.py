"""Qwen3-TTS calls shared by the local TTS worker (nts/app/providers/tts/qwen.py) and nts-worker
(nts-worker/nts_worker/qwen_calls.py is a byte-identical copy – nts/tests/test_remote_tts.py fails on any drift).

Only numpy and the objects passed in (torch module, Qwen3TTSModel class / instance) are used here, so the runner can
carry this file without the rest of the app. qwen-tts 0.1.1 API (QwenLM/Qwen3-TTS):
  Qwen3TTSModel.from_pretrained(id, device_map=..., dtype=..., attn_implementation=...)
  .generate_voice_design(text=[...], instruct=[...], language=[...])               -> (wavs, sr)   [voice_design]
  .create_voice_clone_prompt(ref_audio=path, ref_text=str, x_vector_only_mode=False) -> prompt     [base]
  .generate_voice_clone(text=[...], language=[...], voice_clone_prompt=p, max_new_tokens=n) -> (wavs, sr)
  .get_supported_languages()                                                        -> list | None
"""
from __future__ import annotations

import contextlib
import gc

import numpy as np

QWEN_TTS_VERSION = "0.1.1"      # must equal the qwen-tts pin of requirements-tts.txt and the runner's requirements
EXPECTED_TYPE = {"design": "voice_design", "clone": "base"}


class EmptyAudio(ValueError):
    """The model returned no clip."""


class DeviceUnavailable(RuntimeError):
    """CUDA was requested but torch sees no GPU."""


def resolve_device(torch, requested: str | None, gpu_dtype: str) -> tuple[str, str]:
    """`cuda:N` (GPU required), `cpu`, or `auto` (GPU if visible, else CPU). The CPU always runs in float32
    (bf16/fp16 kernels are slow or missing on many CPUs, incl. ARM64)."""
    dev = (requested or "auto").strip().lower()
    if dev == "auto":
        dev = "cuda:0" if torch.cuda.is_available() else "cpu"
    if dev.startswith("cuda") and not torch.cuda.is_available():
        raise DeviceUnavailable(dev)
    return dev, (gpu_dtype if dev.startswith("cuda") else "float32")


def load_kwargs(torch, device: str, dtype: str, attn_implementation: str | None) -> dict:
    torch_dtype = getattr(torch, dtype, None)
    if torch_dtype is None:
        raise ValueError(f"invalid dtype '{dtype}' (use bfloat16, float16 or float32)")
    kwargs = {"device_map": device, "dtype": torch_dtype}
    if attn_implementation:
        kwargs["attn_implementation"] = attn_implementation
    return kwargs


def model_type(m) -> str | None:
    return getattr(getattr(m, "model", None), "tts_model_type", None)


def _inference(torch):
    fn = getattr(torch, "inference_mode", None)
    return fn() if fn else contextlib.nullcontext()


def clone_prompt(torch, m, ref_audio: str, ref_text: str):
    """Voice-clone prompt of a reference clip (WAV path + its transcript), encoded by the Base model's own 12Hz
    tokenizer."""
    with _inference(torch):
        return m.create_voice_clone_prompt(ref_audio=ref_audio, ref_text=ref_text, x_vector_only_mode=False)


def design_kwargs(texts: list[str], instruct: str, language: str) -> dict:
    return {"text": list(texts), "instruct": [instruct] * len(texts), "language": [language] * len(texts)}


def clone_kwargs(texts: list[str], language: str, prompt, max_new_tokens: int | None) -> dict:
    return {"text": list(texts), "language": [language] * len(texts), "voice_clone_prompt": prompt,
            "max_new_tokens": max_new_tokens}


def generate(torch, m, fn_name: str, seed: int | None, **kw) -> tuple[list[np.ndarray], int]:
    """One generation call. `seed` None leaves torch's RNG alone; `max_new_tokens` None uses the library default.
    Raises torch.cuda.OutOfMemoryError as is (callers decide); an empty result is EmptyAudio."""
    if seed is not None:
        torch.manual_seed(int(seed))
    if kw.get("max_new_tokens") is None:
        kw.pop("max_new_tokens", None)
    with _inference(torch):
        wavs, sr = getattr(m, fn_name)(**kw)
    if not wavs:
        raise EmptyAudio("model returned no audio")
    out = [np.array(w, dtype=np.float32).reshape(-1) for w in wavs]  # copies: the model's tensors can go
    del wavs, kw
    return out, int(sr)


def release_memory(torch, device: str | None) -> None:
    """After a model is dropped: collect, empty the CUDA cache, return freed heap to the OS (glibc)."""
    gc.collect()
    try:
        if torch is not None and torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001 – not glibc (musl/macOS/Windows): nothing to trim
        pass
