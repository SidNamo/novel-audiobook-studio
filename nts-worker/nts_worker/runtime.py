"""The Qwen3-TTS model of this worker: one checkpoint resident at a time (VoiceDesign ↔ Base swaps free the old one
first), loaded on the device `device.choose` picked. The model calls themselves are in qwen_calls.py – a
byte-identical copy of the server's nts/app/providers/tts/qwen_calls.py (the server's tests fail on any drift)."""
from __future__ import annotations

import threading
from collections import OrderedDict

from nts_worker import qwen_calls as QC
from nts_worker import sysinfo


class WorkerError(Exception):
    """A task failure reported to the server: `retryable` puts the task back in the queue."""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class Runtime:
    def __init__(self, cfg, log=None, torch=None, model_cls=None):
        self.cfg = cfg
        self.log = log or (lambda *a, **k: None)
        self._torch, self._Q = torch, model_cls      # injected by tests; imported lazily otherwise
        self._lock = threading.Lock()
        self.model = None
        self.model_id: str | None = None
        self.model_type: str | None = None
        self.device: str | None = None
        self.dtype: str | None = None
        self.languages: list | None = None
        self._prompts: OrderedDict = OrderedDict()

    # ------------------------------------------------------------ imports
    def imports(self):
        if self._torch is None or self._Q is None:
            try:
                import torch
                from qwen_tts import Qwen3TTSModel
            except Exception as e:  # noqa: BLE001 – ImportError or CUDA init errors
                raise WorkerError("qwen_not_installed", f"torch/qwen-tts not usable here: {type(e).__name__}: {e}",
                                  retryable=True) from None
            self._torch, self._Q = torch, Qwen3TTSModel
        return self._torch, self._Q

    def torch_or_none(self):
        try:
            return self.imports()[0]
        except WorkerError:
            return None

    def probe(self) -> dict:
        return sysinfo.probe(self.torch_or_none())

    def resident(self) -> dict | None:
        if self.model is None:
            return None
        return {"model": self.model_id, "device": self.device, "dtype": self.dtype}

    # --------------------------------------------------------------- load
    def loaded(self, model_id: str, device: str | None = None) -> bool:
        return self.model is not None and self.model_id == model_id and (device is None or self.device == device)

    def ensure(self, model_id: str, model_type: str, device: str, dtype: str, on_phase=None) -> None:
        with self._lock:
            if self.loaded(model_id, device):
                return
            torch, Q = self.imports()
            self._unload_locked()
            try:
                kwargs = QC.load_kwargs(torch, device, dtype, self.cfg.attn_implementation or None)
            except ValueError as e:
                raise WorkerError("bad_dtype", str(e)) from None
            if device == "cpu":
                try:
                    torch.set_num_threads(self.cfg.cpu_threads or sysinfo.cpu_count())
                except Exception:  # noqa: BLE001
                    pass
            if on_phase:
                on_phase("model_loading", model=model_id, device=device, dtype=dtype)
            self.log("model_loading", model=model_id, device=device, dtype=dtype)
            try:
                m = Q.from_pretrained(model_id, **kwargs)
            except torch.cuda.OutOfMemoryError as e:  # type: ignore[attr-defined]
                QC.release_memory(torch, device)
                raise WorkerError("gpu_oom", f"GPU out of memory while loading {model_id} on {device}",
                                  retryable=True) from e
            except (OSError, ValueError) as e:
                raise WorkerError("model_load_failed", f"cannot load Qwen checkpoint '{model_id}': {e}") from e
            mtype = QC.model_type(m)
            if mtype != model_type:
                del m
                QC.release_memory(torch, device)
                raise WorkerError("model_incompatible",
                                  f"checkpoint '{model_id}' is tts_model_type={mtype!r}, expected {model_type!r}")
            langs = m.get_supported_languages()
            self.model, self.model_id, self.model_type = m, model_id, mtype
            self.device, self.dtype = device, dtype
            self.languages = list(langs) if langs is not None else None
            self._prompts.clear()
            self.log("model_loaded", model=model_id, device=device, dtype=dtype, rss_mb=sysinfo.rss_mb())

    def unload(self) -> None:
        with self._lock:
            self._unload_locked()

    def _unload_locked(self) -> None:
        if self.model is None:
            return
        old, dev = self.model_id, self.device
        before = sysinfo.rss_mb()
        self.model = None
        self.model_id = self.model_type = None
        self._prompts.clear()
        QC.release_memory(self._torch, dev)
        self.log("model_unloaded", model=old, device=dev, rss_before_mb=before, rss_after_mb=sysinfo.rss_mb())

    # ------------------------------------------------------------- calls
    def _oom(self, e) -> WorkerError:
        dev = self.device
        self.unload()
        return WorkerError("gpu_oom", f"GPU out of memory during synthesis on {dev}", retryable=True)

    def design(self, texts: list[str], instruct: str, language: str, seed: int | None):
        torch, _ = self.imports()
        try:
            return QC.generate(torch, self.model, "generate_voice_design", seed,
                               **QC.design_kwargs(texts, instruct, language))
        except torch.cuda.OutOfMemoryError as e:  # type: ignore[attr-defined]
            raise self._oom(e) from e
        except QC.EmptyAudio as e:
            raise WorkerError("empty_audio", str(e)) from None

    def prompt(self, key: tuple, ref_audio: str, ref_text: str):
        """Voice-clone prompt of a reference clip, cached (LRU, PROMPT_CACHE) per (voice id, reference sha256)."""
        if key in self._prompts:
            self._prompts.move_to_end(key)
            return self._prompts[key]
        torch, _ = self.imports()
        try:
            p = QC.clone_prompt(torch, self.model, ref_audio, ref_text)
        except torch.cuda.OutOfMemoryError as e:  # type: ignore[attr-defined]
            raise self._oom(e) from e
        self._prompts[key] = p
        while len(self._prompts) > self.cfg.prompt_cache:
            self._prompts.popitem(last=False)
        return p

    def has_prompt(self, key: tuple) -> bool:
        return key in self._prompts

    def clone(self, texts: list[str], language: str, prompt, seed: int | None, max_new_tokens: int | None):
        torch, _ = self.imports()
        try:
            return QC.generate(torch, self.model, "generate_voice_clone", seed,
                               **QC.clone_kwargs(texts, language, prompt, max_new_tokens))
        except torch.cuda.OutOfMemoryError as e:  # type: ignore[attr-defined]
            raise self._oom(e) from e
        except QC.EmptyAudio as e:
            raise WorkerError("empty_audio", str(e)) from None
        finally:
            if (self.device or "cpu") == "cpu":
                import gc
                gc.collect()
