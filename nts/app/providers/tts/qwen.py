"""Local Qwen3-TTS providers: VoiceDesign (S6) and Base VoiceClone (S8) (§6.1, §12).

Official API (QwenLM/Qwen3-TTS, qwen-tts 0.1.1):
  Qwen3TTSModel.from_pretrained(id, device_map=..., dtype=..., attn_implementation=...)
  .generate_voice_design(text, instruct, language)              -> (wavs, sr)   [tts_model_type == voice_design]
  .create_voice_clone_prompt(ref_audio, ref_text)                -> prompt items [tts_model_type == base]
  .generate_voice_clone(text, language, voice_clone_prompt=...)  -> (wavs, sr)
  .get_supported_languages()                                     -> list | None
Nothing here fakes success: if torch / qwen-tts / CUDA / the checkpoint is not
available, a ResourceUnavailable error puts the job in `waiting_resource`.
"""
from __future__ import annotations

import gc
import threading
from collections import OrderedDict

import numpy as np

from app.domain import languages
from app.providers.base import (AudioSegment, PermanentError, ProviderCapabilities, ProviderMeta,
                                ResourceUnavailable, VoiceCandidate)
from app.providers.tts import qwen_calls as QC
from app.storage.files import stable_hash

LICENSE_NOTE = "Qwen3-TTS (Apache-2.0, QwenLM/Qwen3-TTS)"


class QwenRuntime:
    """Keeps at most one Qwen model resident (GPU concurrency 1, §9.1): loading another checkpoint (VoiceDesign ↔
    Base) first drops the old one and collects it, so the two never share memory. On the CPU the free memory is
    checked before a load (TASK-065), torch uses TTS_CPU_THREADS threads and every generation runs under
    torch.inference_mode with its intermediate tensors released right after."""

    def __init__(self, settings, log=None):
        self.s = settings
        self.log = log
        self._lock = threading.Lock()
        self._model = None
        self._model_id = None
        self._caps: dict[str, ProviderCapabilities] = {}
        self.generation = 0          # bumped on every load: prompts built with an older model are dropped
        self.activity = None         # callable(phase, **fields) set by the worker (what it is doing right now)

    def loaded(self, model_id: str) -> bool:
        return self._model is not None and self._model_id == model_id

    def _phase(self, phase: str, **fields) -> None:
        if self.activity:
            try:
                self.activity(phase, **fields)
            except Exception:  # noqa: BLE001 – display only, never breaks a load
                pass

    def available_mb(self) -> int | None:
        from app.sysmem import available_mb
        return available_mb()

    def _check_memory(self, model_id: str, device: str, dtype: str) -> None:
        """Refuse a CPU load that cannot fit (the kernel would SIGKILL the worker mid-load, again and again)."""
        if not device.startswith("cpu") or self.s.tts_min_free_mb == 0:
            return
        from app.config import model_memory_mb
        need = self.s.tts_min_free_mb if self.s.tts_min_free_mb > 0 else model_memory_mb(model_id, dtype)
        avail = self.available_mb()
        if not need or avail is None or avail >= need:
            return
        if self.log:
            self.log.app("tts_memory_insufficient", level="WARNING", provider="qwen3-tts", model=model_id,
                         counts={"avail_mb": avail, "need_mb": need})
        raise ResourceUnavailable(
            f"메모리 부족으로 모델을 올리지 않음: {model_id}({dtype}) 약 {need / 1024:.1f}GB 필요, 가용 {avail / 1024:.1f}GB. "
            "다른 프로그램을 줄이거나 QWEN_TTS_MODEL=Qwen/Qwen3-TTS-12Hz-0.6B-Base 로 바꾸세요(10분마다 다시 확인).",
            code="insufficient_memory", retry_after_s=600)

    def _imports(self):
        try:
            import torch  # noqa: F401
            from qwen_tts import Qwen3TTSModel  # noqa: F401
        except Exception as e:  # ImportError or CUDA init errors
            raise ResourceUnavailable(f"qwen-tts/torch not available in this worker: {type(e).__name__}: {e}",
                                      code="qwen_not_installed") from None
        import torch
        from qwen_tts import Qwen3TTSModel
        return torch, Qwen3TTSModel

    def unload(self) -> None:
        with self._lock:
            self._unload_locked()

    def _unload_locked(self) -> None:
        """Drop the resident model and make sure its memory really goes back to the OS before another checkpoint
        is loaded (server: ~14 GiB resident with two 1.7B float32 checkpoints → host OOM killer). glibc keeps freed
        heap in its arenas, so after gc a malloc_trim(0) returns it; RSS before/after is logged (`model_unloaded`)."""
        if self._model is not None:
            from app.sysmem import rss_mb
            before, old = rss_mb(), self._model_id
            self._model = None
            self._model_id = None
            gc.collect()
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
            _malloc_trim()
            if self.log:
                self.log.app("model_unloaded", provider="qwen3-tts", model=old,
                             counts={"rss_before_mb": before, "rss_after_mb": rss_mb()})

    def get(self, model_id: str, expected_type: str):
        if not model_id:
            raise PermanentError("Qwen model not configured in .env", code="model_not_configured")
        with self._lock:
            if self._model is not None and self._model_id == model_id:
                return self._model
            torch, Q = self._imports()
            device, dtype = self.resolve_device(torch)
            self._unload_locked()
            try:
                kwargs = QC.load_kwargs(torch, device, dtype, self.s.qwen_attn_implementation)
            except ValueError:
                raise PermanentError(f"invalid QWEN_DTYPE '{dtype}' (use bfloat16, float16 or float32)",
                                     code="bad_dtype") from None
            self._check_memory(model_id, device, dtype)
            if device.startswith("cpu"):
                from app.sysmem import cpu_count
                try:
                    torch.set_num_threads(self.s.tts_cpu_threads or cpu_count())
                except Exception:  # noqa: BLE001
                    pass
            self._phase("model_loading", model=model_id, device=device, dtype=dtype)
            try:
                m = Q.from_pretrained(model_id, **kwargs)
            except torch.cuda.OutOfMemoryError as e:  # type: ignore[attr-defined]
                self._unload_locked()
                raise ResourceUnavailable(f"GPU out of memory while loading {model_id}", code="gpu_oom") from e
            except (OSError, ValueError) as e:
                raise PermanentError(f"cannot load Qwen checkpoint '{model_id}': {e}", code="model_load_failed") from e
            mtype = QC.model_type(m)
            if mtype != expected_type:
                raise PermanentError(f"checkpoint '{model_id}' is tts_model_type={mtype!r}, expected {expected_type!r}",
                                     code="model_incompatible")
            self._model, self._model_id = m, model_id
            self.generation += 1
            self.device = device
            self._phase("model_loaded", model=model_id, device=device, dtype=dtype)
            if self.log:
                self.log.app("model_loaded", provider="qwen3-tts", model=model_id, model_type=mtype, device=device,
                             dtype=dtype)
            return m

    device: str | None = None

    def resolve_device(self, torch) -> tuple[str, str]:
        """QWEN_DEVICE: `cuda:N` (GPU required), `cpu`, or `auto` (GPU if visible, else CPU).
        CPU always runs in float32 (bf16/fp16 kernels are slow or missing on many CPUs, incl. ARM64)."""
        try:
            return QC.resolve_device(torch, self.s.qwen_device, self.s.qwen_dtype)
        except QC.DeviceUnavailable:
            raise ResourceUnavailable("CUDA GPU not available to the worker (check the NVIDIA driver / NVIDIA Container "
                                      "Toolkit, or use COMPOSE_PROFILES=tts-cpu)", code="gpu_unavailable") from None

    def capabilities(self, model_id: str, expected_type: str) -> ProviderCapabilities:
        key = f"{model_id}:{expected_type}"
        if key in self._caps:
            return self._caps[key]
        try:
            m = self.get(model_id, expected_type)
        except (ResourceUnavailable, PermanentError) as e:
            if getattr(e, "code", None) == "insufficient_memory":
                raise  # keep its 10-minute re-check (not "model unavailable")
            return ProviderCapabilities(provider="qwen3-tts", model=model_id, available=False, reason=str(e))
        langs = m.get_supported_languages()
        caps = ProviderCapabilities(provider="qwen3-tts", model=model_id, available=True,
                                    languages=list(langs) if langs is not None else None,
                                    voice_design=expected_type == "voice_design", voice_clone=expected_type == "base",
                                    emotion_control=expected_type == "voice_design",
                                    reference_audio_required=expected_type == "base",
                                    ref_text_required=expected_type == "base", usage_reported=False,
                                    extra={"tts_model_type": expected_type, "license": LICENSE_NOTE,
                                           "device": self.device})
        self._caps[key] = caps
        return caps

    def generate(self, fn_name: str, model_id: str, expected_type: str, seed: int | None, **kw):
        torch, _ = self._imports()
        m = self.get(model_id, expected_type)
        try:
            out, sr = QC.generate(torch, m, fn_name, seed, **kw)
        except torch.cuda.OutOfMemoryError as e:  # type: ignore[attr-defined]
            self.unload()
            raise ResourceUnavailable("GPU out of memory during synthesis", code="gpu_oom", retry_after_s=120) from e
        except QC.EmptyAudio as e:
            raise PermanentError(str(e), code="empty_audio") from None
        if (self.device or "cpu").startswith("cpu"):
            gc.collect()  # CPU: release intermediate tensors of this segment before the next one
        return out, sr


def _malloc_trim() -> None:
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001 – not glibc (musl/macOS): nothing to trim
        pass


def language_arg(tag: str, caps: ProviderCapabilities, extra_tags: dict | None = None) -> str:
    name = languages.qwen_language_name(tag, caps.languages, extra_tags)
    if name is None:
        raise PermanentError(f"language {tag} is not supported by {caps.model}", code="tts_language_unsupported")
    return name.title()


class QwenVoiceDesignProvider:
    name = "qwen3-tts-voicedesign"

    def __init__(self, runtime: QwenRuntime, model_id: str, extra_tags: dict | None = None):
        self.rt = runtime
        self.model_id = model_id
        self.extra_tags = extra_tags or {}

    def capabilities(self) -> ProviderCapabilities:
        return self.rt.capabilities(self.model_id, "voice_design")

    def design(self, localized_profile: dict, sample_texts: list[str], language: str, options: dict) -> list[VoiceCandidate]:
        caps = self.capabilities()
        if not caps.available:
            raise ResourceUnavailable(caps.reason or "VoiceDesign model unavailable")
        lang = language_arg(language, caps, self.extra_tags)
        instruct = options["instruct"]
        wavs, sr = self.rt.generate("generate_voice_design", self.model_id, "voice_design", options.get("seed"),
                                    **QC.design_kwargs(sample_texts, instruct, lang))
        cfg = stable_hash({"model": self.model_id, "instruct": instruct, "seed": options.get("seed")})
        return [VoiceCandidate(audio=w, sample_rate=sr, text=t,
                               meta=ProviderMeta(provider="qwen3-tts", model=self.model_id, config_hash=cfg,
                                                 input_snapshot_hash=None, schema_version=1,
                                                 unit_id=options.get("unit_id", ""), usage={"known": False}))
                for w, t in zip(wavs, sample_texts)]


class QwenTTSProvider:
    name = "qwen3-tts-base"

    def __init__(self, runtime: QwenRuntime, model_id: str, extra_tags: dict | None = None):
        self.rt = runtime
        self.model_id = model_id
        self.extra_tags = extra_tags or {}
        self._prompts: OrderedDict[str, object] = OrderedDict()  # LRU, TTS_PROMPT_CACHE entries
        self._prompt_gen = None

    def capabilities(self) -> ProviderCapabilities:
        return self.rt.capabilities(self.model_id, "base")

    @property
    def device(self) -> str | None:
        return self.rt.device

    def _cache_limit(self) -> int:
        return max(1, int(getattr(self.rt.s, "tts_prompt_cache", 32) or 32))

    def has_prompt(self, voice_id: str) -> bool:
        return self._prompt_gen == self.rt.generation and voice_id in self._prompts

    def prepare(self, voice: dict) -> None:
        """Build (and cache) the voice-clone prompt of an approved voice."""
        self._prompt(voice)

    def _prompt(self, voice: dict):
        key = voice["id"]
        m = self.rt.get(self.model_id, "base")
        if self._prompt_gen != self.rt.generation:  # the model was (re)loaded: prompts of the old one are invalid
            self._prompts.clear()
            self._prompt_gen = self.rt.generation
        if key in self._prompts:
            self._prompts.move_to_end(key)
            return self._prompts[key]
        p = QC.clone_prompt(self.rt._imports()[0], m, voice["ref_audio_abs"], voice["ref_text"])
        self._prompts[key] = p
        while len(self._prompts) > self._cache_limit():
            self._prompts.popitem(last=False)
        return p

    def synthesize_batch(self, texts: list[str], voice: dict, language: str, seed: int | None = None,
                         max_new_tokens: int | None = None) -> tuple[list[np.ndarray], int]:
        caps = self.capabilities()
        if not caps.available:
            raise ResourceUnavailable(caps.reason or "TTS model unavailable")
        lang = language_arg(language, caps, self.extra_tags)
        prompt = self._prompt(voice)
        return self.rt.generate("generate_voice_clone", self.model_id, "base", seed,
                                **QC.clone_kwargs(texts, lang, prompt, max_new_tokens))

    def synthesize(self, spoken_segment: dict, approved_voice: dict, language: str, style: dict) -> AudioSegment:
        wavs, sr = self.synthesize_batch([spoken_segment["text"]], approved_voice, language)
        return AudioSegment(audio=wavs[0], sample_rate=sr,
                            meta=ProviderMeta(provider="qwen3-tts", model=self.model_id,
                                              config_hash=stable_hash({"model": self.model_id, "voice": approved_voice["id"]}),
                                              input_snapshot_hash=None, schema_version=1,
                                              unit_id=spoken_segment.get("id", ""), usage={"known": False}))
