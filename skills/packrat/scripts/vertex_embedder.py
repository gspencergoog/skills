"""Opt-in Vertex AI text-embedding backend and embedder backend selection.

The default backend (`auto`) keeps the local ONNX / deterministic behavior in
`embedder.py`. Setting `PACKRAT_EMBEDDER=vertex` (or `"embedder": {"backend":
"vertex"}` in `~/.config/packrat/config.json`) switches every packrat process to
Vertex AI embeddings over REST, authenticated with Application Default
Credentials, so no model weights are downloaded.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import random
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from models import EMBEDDING_DIM, TextChunk, l2_normalize

EmbedderBackend = Literal["auto", "deterministic", "vertex"]
VALID_EMBEDDER_BACKENDS: tuple[EmbedderBackend, ...] = (
    "auto",
    "deterministic",
    "vertex",
)

DEFAULT_VERTEX_LOCATION = "us-central1"
DEFAULT_VERTEX_MODEL = "text-embedding-005"

# Documented per-request limits: 250 texts and 20,000 input tokens (gemini-embedding-001: 1 text).
MAX_TEXTS_PER_REQUEST = 250
_SINGLE_TEXT_MODELS = frozenset({"gemini-embedding-001"})
_TOKEN_LIMIT_HINTS = ("count", "limit", "max", "exceed")
# ~3 chars per token keeps a full request under the 20,000-token cap; a 400 still splits the batch.
MAX_CHARS_PER_REQUEST = 60_000
# The API truncates each text at 2,048 tokens anyway; trimming first bounds the request size.
MAX_CHARS_PER_TEXT = 8_000

_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_TOKEN_TTL_SEC = 45 * 60

_PROJECT_RE = re.compile(r"^[a-z][a-z0-9.:-]{4,61}[a-z0-9]$")
_LOCATION_RE = re.compile(r"^[a-z0-9-]{1,40}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._@-]{1,80}$")

Transport = Callable[[str, bytes, Mapping[str, str], float], tuple[int, bytes]]
"""`(url, body, headers, timeout_s) -> (status, response_body)` for one HTTPS POST."""


class EmbeddingBackendError(RuntimeError):
    """A configured remote embedding backend is misconfigured, unauthenticated, or failing."""


@dataclass(frozen=True)
class EmbedderConfig:
    """Embedder backend selection loaded from `config.json` and `PACKRAT_*` env vars."""

    backend: EmbedderBackend = "auto"
    vertex_project: str = ""
    vertex_location: str = DEFAULT_VERTEX_LOCATION
    vertex_model: str = DEFAULT_VERTEX_MODEL


def vertex_model_id(model: str) -> str:
    """Returns the `chunk_embeddings.model_id` for a Vertex model at 384 dims."""
    return f"vertex:{model}@{EMBEDDING_DIM}"


def _read_embedder_section(cfg_path: Path) -> Mapping[str, Any]:
    if not cfg_path.is_file():
        return {}
    loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise TypeError(f"Client config {cfg_path} must be a JSON object.")
    section = loaded.get("embedder")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise TypeError(f"Client config {cfg_path} `embedder` must be a JSON object.")
    return section


def _pick(env_map: Mapping[str, str], env_key: str, section_value: Any) -> str:
    env_value = str(env_map.get(env_key) or "").strip()
    return env_value or str(section_value or "").strip()


def load_embedder_config(
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> EmbedderConfig:
    """Loads `EmbedderConfig` from `config.json` `embedder`, overridden by `PACKRAT_*` env vars."""
    env_map = os.environ if env is None else env
    home = Path(str(env_map.get("HOME") or "").strip() or Path.home()).expanduser()
    cfg_path = (
        Path(config_path).expanduser()
        if config_path is not None
        else home / ".config" / "packrat" / "config.json"
    )
    section = _read_embedder_section(cfg_path)
    backend = _pick(env_map, "PACKRAT_EMBEDDER", section.get("backend")).lower()
    backend = backend or "auto"
    if backend not in VALID_EMBEDDER_BACKENDS:
        raise ValueError(
            f"Invalid embedder backend {backend!r}; expected one of {list(VALID_EMBEDDER_BACKENDS)}."
        )
    project = _pick(env_map, "PACKRAT_VERTEX_PROJECT", section.get("project"))
    return EmbedderConfig(
        backend=backend,  # type: ignore[arg-type]
        vertex_project=project or _pick(env_map, "GOOGLE_CLOUD_PROJECT", None),
        vertex_location=_pick(
            env_map, "PACKRAT_VERTEX_LOCATION", section.get("location")
        )
        or DEFAULT_VERTEX_LOCATION,
        vertex_model=_pick(env_map, "PACKRAT_VERTEX_MODEL", section.get("model"))
        or DEFAULT_VERTEX_MODEL,
    )


def _urllib_transport(
    url: str, body: bytes, headers: Mapping[str, str], timeout: float
) -> tuple[int, bytes]:
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """Surfaces 3xx as errors so the bearer token never follows a redirect."""

        def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return int(exc.code), exc.read()


def _fetch_adc_token() -> str:
    """Returns an ADC access token via `google-auth` when installed, else the `gcloud` CLI."""
    try:
        import google.auth  # type: ignore[import-not-found]
        import google.auth.transport.requests  # type: ignore[import-not-found]
    except ImportError:
        pass
    else:
        try:
            creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            creds.refresh(google.auth.transport.requests.Request())
        except Exception as exc:
            raise EmbeddingBackendError(
                f"Application Default Credentials unavailable ({exc}); "
                "run `gcloud auth application-default login`."
            ) from exc
        token = creds.token.strip() if isinstance(creds.token, str) else ""
        if not token:
            raise EmbeddingBackendError(
                "Application Default Credentials returned an empty token; "
                "run `gcloud auth application-default login`."
            )
        return token
    try:
        proc = subprocess.run(
            ["gcloud", "auth", "application-default", "print-access-token"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EmbeddingBackendError(
            f"Could not run `gcloud` for Vertex AI credentials ({exc}); "
            "install the Google Cloud SDK or `google-auth`."
        ) from exc
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        raise EmbeddingBackendError(
            "Not authenticated for Vertex AI; run `gcloud auth application-default login`."
        )
    return token


class _CachedToken:
    """Process-wide access token cache shared by every `VertexEmbedder`."""

    def __init__(self, fetch: Callable[[], str]) -> None:
        self._fetch = fetch
        self._lock = threading.Lock()
        self._token = ""
        self._expires_at = 0.0

    def __call__(self, *, stale_token: str = "") -> str:
        """Returns the cached token, refetching it if expired or equal to `stale_token`.

        Comparing against the rejected token lets concurrent 401s share one refresh.
        """
        with self._lock:
            rejected = bool(stale_token) and stale_token == self._token
            if rejected or not self._token or time.monotonic() >= self._expires_at:
                self._token = self._fetch()
                self._expires_at = time.monotonic() + _TOKEN_TTL_SEC
            return self._token


_ADC_TOKEN = _CachedToken(_fetch_adc_token)


def _plan_batches(texts: Sequence[str], max_texts: int) -> list[list[int]]:
    """Groups text indices into requests bounded by `max_texts` and `MAX_CHARS_PER_REQUEST`."""
    batches: list[list[int]] = []
    current: list[int] = []
    chars = 0
    for idx, text in enumerate(texts):
        if current and (
            len(current) >= max_texts or chars + len(text) > MAX_CHARS_PER_REQUEST
        ):
            batches.append(current)
            current, chars = [], 0
        current.append(idx)
        chars += len(text)
    if current:
        batches.append(current)
    return batches


def _error_detail(body: bytes) -> str:
    try:
        message = json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = body.decode("utf-8", errors="replace")
    return str(message)[:300]


class VertexEmbedder:
    """Vertex AI text embeddings truncated to 384 dims via `outputDimensionality`.

    Documents use task type `RETRIEVAL_DOCUMENT` and queries `RETRIEVAL_QUERY`,
    which replaces the instruction prefix the Arctic model needs.
    """

    def __init__(
        self,
        project: str,
        location: str = DEFAULT_VERTEX_LOCATION,
        model: str = DEFAULT_VERTEX_MODEL,
        *,
        transport: Transport = _urllib_transport,
        token_provider: Callable[..., str] = _ADC_TOKEN,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 5,
        timeout_s: float = 60.0,
    ) -> None:
        if not project:
            raise EmbeddingBackendError(
                "Vertex embedder selected but no project is set; set "
                "PACKRAT_VERTEX_PROJECT or `embedder.project` in ~/.config/packrat/config.json."
            )
        for label, value, pattern in (
            ("project", project, _PROJECT_RE),
            ("location", location, _LOCATION_RE),
            ("model", model, _MODEL_RE),
        ):
            if not pattern.fullmatch(value):
                raise EmbeddingBackendError(f"Invalid Vertex {label} {value!r}.")
        host = (
            "aiplatform.googleapis.com"
            if location == "global"
            else f"{location}-aiplatform.googleapis.com"
        )
        self.model_id = vertex_model_id(model)
        self._url = (
            f"https://{host}/v1/projects/{project}/locations/{location}"
            f"/publishers/google/models/{model}:predict"
        )
        self._project = project
        self.preferred_batch_size = (
            1 if model in _SINGLE_TEXT_MODELS else MAX_TEXTS_PER_REQUEST
        )
        self._transport = transport
        self._token_provider = token_provider
        self._sleep = sleep
        self._max_attempts = max(1, max_attempts)
        self._timeout_s = timeout_s

    @classmethod
    def from_config(cls, config: EmbedderConfig) -> VertexEmbedder:
        """Builds a `VertexEmbedder` from a loaded `EmbedderConfig`."""
        return cls(
            config.vertex_project,
            config.vertex_location,
            config.vertex_model,
        )

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Computes 384-dim L2-normalized document embeddings."""
        return self._embed(texts, "RETRIEVAL_DOCUMENT")

    def embed_chunks(self, chunks: Sequence[TextChunk]) -> list[list[float]]:
        """Computes 384-dim document embeddings for structured chunks."""
        from embedder import _format_chunk_for_embedding

        return self.embed_texts([_format_chunk_for_embedding(ch) for ch in chunks])

    def embed_query(self, query: str) -> list[float]:
        """Computes a 384-dim query embedding."""
        return self._embed([query], "RETRIEVAL_QUERY")[0]

    def _embed(self, texts: Sequence[str], task_type: str) -> list[list[float]]:
        vectors: list[list[float]] = [[0.0] * EMBEDDING_DIM for _ in texts]
        live: list[int] = []
        trimmed: list[str] = []
        for i, text in enumerate(texts):
            if stripped := text.strip():
                live.append(i)
                trimmed.append(stripped[:MAX_CHARS_PER_TEXT])
        for batch in _plan_batches(trimmed, self.preferred_batch_size):
            batch_vecs = self._predict([trimmed[i] for i in batch], task_type)
            for i, vec in zip(batch, batch_vecs):
                vectors[live[i]] = vec
        return vectors

    def _predict(self, texts: list[str], task_type: str) -> list[list[float]]:
        """Embeds one request, halving the batch when Vertex rejects its token count."""
        status, body, transport_exc = self._post(texts, task_type)
        if transport_exc is not None:
            raise EmbeddingBackendError(
                f"Vertex AI request failed ({transport_exc})."
            ) from transport_exc
        detail = _error_detail(body) if status != 200 else ""
        low = detail.lower()
        too_many_tokens = (
            status == 400
            and "token" in low
            and any(hint in low for hint in _TOKEN_LIMIT_HINTS)
        )
        if too_many_tokens and len(texts) > 1:
            mid = len(texts) // 2
            return self._predict(texts[:mid], task_type) + self._predict(
                texts[mid:], task_type
            )
        if status != 200:
            raise EmbeddingBackendError(
                f"Vertex AI embeddings failed: HTTP {status}: {detail}"
            )
        return self._parse_predictions(body, len(texts))

    def _post(
        self, texts: list[str], task_type: str
    ) -> tuple[int, bytes, Exception | None]:
        """POSTs with retries; a single 401 token refresh does not use up an attempt."""
        payload = json.dumps(
            {
                "instances": [{"content": t, "task_type": task_type} for t in texts],
                "parameters": {
                    "outputDimensionality": EMBEDDING_DIM,
                    "autoTruncate": True,
                },
            }
        ).encode("utf-8")
        refreshed = False
        attempt = 0
        status, body, transport_exc = 0, b"", None
        token = ""
        while attempt < self._max_attempts:
            token = self._token_provider(stale_token=token if status == 401 else "")
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
                "x-goog-user-project": self._project,
            }
            try:
                status, body = self._transport(
                    self._url, payload, headers, self._timeout_s
                )
                transport_exc = None
            except (OSError, http.client.HTTPException) as exc:
                status, body, transport_exc = 0, b"", exc
            if status == 401 and not refreshed:
                refreshed = True
                continue
            if transport_exc is None and status not in _RETRYABLE_STATUSES:
                return status, body, None
            attempt += 1
            if attempt < self._max_attempts:
                self._sleep(min(30.0, 2.0 ** (attempt - 1)) + random.uniform(0, 0.5))
        return status, body, transport_exc

    @staticmethod
    def _parse_predictions(body: bytes, expected: int) -> list[list[float]]:
        try:
            predictions = json.loads(body)["predictions"]
            raw = [p["embeddings"]["values"] for p in predictions]
            shape_ok = len(raw) == expected and all(
                isinstance(v, list) and len(v) == EMBEDDING_DIM for v in raw
            )
            vectors = [[float(x) for x in v] for v in raw] if shape_ok else []
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingBackendError(
                f"Unexpected Vertex AI response ({exc})."
            ) from exc
        if not shape_ok:
            raise EmbeddingBackendError(
                f"Vertex AI returned {len(raw)} vectors (expected {expected} x {EMBEDDING_DIM})."
            )
        if not all(math.isfinite(x) for vec in vectors for x in vec):
            raise EmbeddingBackendError("Vertex AI returned non-finite vector values.")
        return [list(l2_normalize(vec)) for vec in vectors]
