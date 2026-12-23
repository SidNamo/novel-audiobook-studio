"""Provider contracts (§10.1, §10.2).

Only the points that are likely to be swapped are interfaces. Real implementations
in this version: rule-based + Groq or Cloudflare Workers AI (text, chosen per
stage on the settings screen) and local Qwen3-TTS (voice). No other vendor adapters, empty stubs
or fake-success providers exist.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ProviderMeta:
    provider: str
    model: str | None
    config_hash: str
    input_snapshot_hash: str | None
    schema_version: int
    unit_id: str
    diagnostics: list = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"known": False})


@dataclass
class ProviderCapabilities:
    provider: str
    model: str | None
    available: bool
    reason: str | None = None
    languages: list[str] | None = None          # None = unknown / not reported
    voice_design: bool = False
    voice_clone: bool = False
    emotion_control: bool = False
    reference_audio_required: bool = False
    ref_text_required: bool = False
    usage_reported: bool = False
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class NormalizedChunk:
    segments: list[dict]
    items: list[dict]
    meta: ProviderMeta


@dataclass
class SourceAnnotations:
    annotations: list[dict]
    characters: list[dict]
    scene_summary: str | None
    meta: ProviderMeta


@dataclass
class TranslatedSegments:
    segments: list[dict]          # {source_ids:[...], text:str}
    meta: ProviderMeta


@dataclass
class VoiceCandidate:
    audio: Any                    # numpy float32 mono
    sample_rate: int
    text: str
    meta: ProviderMeta


@dataclass
class AudioSegment:
    audio: Any
    sample_rate: int
    meta: ProviderMeta


class PreprocessingProvider(Protocol):
    name: str

    def process(self, source_chunk: list[dict], source_ranges: list[tuple[int, int]], options: dict) -> NormalizedChunk: ...


class AnalysisProvider(Protocol):
    name: str

    def analyze(self, source_segments: list[dict], source_context: dict, character_registry: list[dict],
                schema: dict) -> SourceAnnotations: ...


class TranslationProvider(Protocol):
    name: str

    def translate(self, source_segments: list[dict], source_annotations: dict, source_lang: str, target_lang: str,
                  glossary: list[dict], context: dict, style: str) -> TranslatedSegments: ...


class VoiceDesignProvider(Protocol):
    name: str

    def capabilities(self) -> ProviderCapabilities: ...

    def design(self, localized_profile: dict, sample_texts: list[str], language: str, options: dict) -> list[VoiceCandidate]: ...


class TTSProvider(Protocol):
    name: str

    def capabilities(self) -> ProviderCapabilities: ...

    def synthesize(self, spoken_segment: dict, approved_voice: dict, language: str, style: dict) -> AudioSegment: ...


class AudioProcessor(Protocol):
    name: str

    def package(self, audio_segments: list[dict], part_policy: dict) -> dict: ...


class ProviderError(Exception):
    """Base error. `retryable` drives scheduler behaviour; `wait_state` maps to a run state."""

    def __init__(self, message: str, *, retryable: bool = False, wait_state: str | None = None,
                 retry_after_s: float | None = None, code: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.wait_state = wait_state
        self.retry_after_s = retry_after_s
        self.code = code or type(self).__name__


class CredentialMissing(ProviderError):
    def __init__(self, message="API key is not configured"):  # the adapters name the connection
        super().__init__(message, retryable=False, wait_state="waiting_credential", code="credential_missing")


class CredentialInvalid(ProviderError):
    def __init__(self, message="Groq rejected the API key (401)"):
        super().__init__(message, retryable=False, wait_state="waiting_credential", code="credential_invalid")


# Quota wait scopes. Minute scopes clear by themselves within about a minute (local pacing of GROQ_/CF_RPM/TPM_LIMIT,
# Groq per-minute limits, Cloudflare rate limit / capacity, a short Retry-After); daily scopes need the day's quota
# to reset (Groq TPD/RPD, Cloudflare's daily free allocation, the local CF_DAILY_NEURON_BUDGET).
WAIT_SCOPES = ("local_tpm", "local_rpm", "groq_tpm", "groq_rpm", "groq_429", "groq_tpd", "groq_rpd",
               "cf_rpm", "cf_capacity", "cf_daily", "cf_budget", "nvidia_rpm", "nvidia_daily")
DAILY_SCOPES = ("groq_tpd", "groq_rpd", "cf_daily", "cf_budget", "nvidia_daily")


def quota_scope(message: str, retry_after_s: float | None = None) -> str:
    """Classify a quota message (local limiter text or Groq's 429 message) into a WAIT_SCOPES code."""
    m = (message or "").lower()
    if "local groq_tpm_limit" in m or "local cf_tpm_limit" in m or "local nvidia_tpm_limit" in m:
        return "local_tpm"
    if "local groq_rpm_limit" in m or "local cf_rpm_limit" in m or "local nvidia_rpm_limit" in m:
        return "local_rpm"
    if "nvidia_daily_request_limit" in m:
        return "nvidia_daily"
    if "nvidia 429" in m:
        return "nvidia_daily" if retry_after_s is not None and retry_after_s > 3600 else "nvidia_rpm"
    if "cf_daily_neuron_budget" in m:
        return "cf_budget"
    if "daily free allocation" in m or "cloudflare daily" in m:
        return "cf_daily"
    if "capacity temporarily exceeded" in m or "cloudflare capacity" in m:
        return "cf_capacity"
    if "cloudflare 429" in m:
        return "cf_rpm"
    if "(rpd)" in m or "requests per day" in m:
        return "groq_rpd"
    if "per day" in m or "(tpd)" in m:
        return "groq_tpd"
    if ("per minute" in m and "token" in m) or "(tpm)" in m:
        return "groq_tpm"
    if "per minute" in m or "(rpm)" in m:
        return "groq_rpm"
    if retry_after_s is not None and retry_after_s > 3600:
        return "groq_tpd"
    return "groq_429"


class QuotaExceeded(ProviderError):
    def __init__(self, message: str, retry_after_s: float | None, scope: str | None = None):
        super().__init__(message, retryable=True, wait_state="waiting_quota", retry_after_s=retry_after_s,
                         code="rate_limited")
        self.scope = scope or quota_scope(message, retry_after_s)

    @property
    def daily(self) -> bool:
        return self.scope in DAILY_SCOPES


class Interrupted(Exception):
    """The user paused/cancelled the job while it was waiting (pacing) – stop now, keep everything stored.
    Not a ProviderError: the job state was already set by the user and must not be changed."""


class TransientError(ProviderError):
    def __init__(self, message: str, retry_after_s: float | None = None, code="transient"):
        super().__init__(message, retryable=True, retry_after_s=retry_after_s, code=code)


class ProviderOverloaded(TransientError):
    """The provider answered 503 / 529 "Overloaded" (its own queue is full) – or this model is still in its overload
    backoff / slowed-down pacing and the request was not sent (`sent` False). Never counts as a job failure: the job
    waits `retry_after_s` and continues (TASK-080, app/providers/overload.py)."""

    def __init__(self, message: str, retry_after_s: float | None = None, *, provider: str | None = None,
                 model: str | None = None, streak: int = 0, sent: bool = True, why: str | None = None):
        super().__init__(message, retry_after_s=retry_after_s, code="provider_overloaded")
        self.provider = provider
        self.model = model
        self.streak = streak
        self.sent = sent
        self.why = why


class PermanentError(ProviderError):
    def __init__(self, message: str, code="permanent"):
        super().__init__(message, retryable=False, code=code)


class RequestTooLarge(ProviderError):
    """One request would exceed the per-request token budget / model TPM (HTTP 413). Callers split the unit."""

    def __init__(self, message: str):
        super().__init__(message, retryable=False, code="request_too_large")


class OutputTruncated(RequestTooLarge):
    """The model answer was cut at max_completion_tokens (finish_reason "length"). Re-sending the same request would
    be cut at the same place, so it is never re-sent as is: callers split the unit (same path as RequestTooLarge)."""

    def __init__(self, message: str, *, completion_tokens: int | None = None, max_completion_tokens: int | None = None):
        super().__init__(message)
        self.code = "output_truncated"
        self.completion_tokens = completion_tokens
        self.max_completion_tokens = max_completion_tokens


class ResponseTimeout(RequestTooLarge):
    """The same call got no answer in time (ReadTimeout / 408 / 504) TEXT_TIMEOUT_SPLIT_AFTER times in a row
    (TASK-084): the caller splits the unit like a too-large request, so each half needs a shorter answer.
    Raised by the text router only for multi-unit calls whose caller has a lossless split path."""

    def __init__(self, message: str, *, timeouts: int = 0):
        super().__init__(message)
        self.code = "response_timeout"
        self.timeouts = timeouts


class ResourceUnavailable(ProviderError):
    def __init__(self, message: str, retry_after_s: float | None = 300, code="resource_unavailable"):
        super().__init__(message, retryable=True, wait_state="waiting_resource", retry_after_s=retry_after_s, code=code)


class ValidationFailed(ProviderError):
    def __init__(self, message: str, details: Any = None, *, format_error: bool = False):
        super().__init__(message, retryable=True, code="response_validation_failed")
        self.details = details
        # the answer broke the JSON format itself (not JSON / wrong top-level shape) – counted per model (TASK-080)
        self.format_error = format_error
