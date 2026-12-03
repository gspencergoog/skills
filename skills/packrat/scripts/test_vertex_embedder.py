"""Unit tests for the opt-in Vertex AI embedder backend using a fake HTTP transport."""

from __future__ import annotations

import argparse
import http.client
import io
import json
import math
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

import packrat
import remote_client
from db_store import PackratStore
from embedder import (
    DETERMINISTIC_MODEL_ID,
    DeterministicHashEmbedder,
    get_default_embedder,
    get_default_embedder_model_id,
    sync_repo_embeddings,
)
from models import (
    EMBEDDING_DIM,
    ClientConfig,
    HttpHelperError,
    TextChunk,
    compute_content_sha256,
    utc_now_iso,
)
from search_engine import hybrid_rrf_search
from vertex_embedder import (
    MAX_CHARS_PER_REQUEST,
    MAX_TEXTS_PER_REQUEST,
    EmbedderConfig,
    EmbeddingBackendError,
    Transport,
    VertexEmbedder,
    _CachedToken,
    _fetch_adc_token,
    _urllib_transport,
    load_embedder_config,
)

VERTEX_CONFIG = EmbedderConfig(backend="vertex", vertex_project="my-proj-123")


class FakeTransport:
    """Records POSTs and replays queued `(status, body)` responses or echoes vectors."""

    def __init__(
        self, responses: Sequence[tuple[int, object] | Exception] = ()
    ) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, Mapping[str, str]]] = []

    def __call__(
        self, url: str, body: bytes, headers: Mapping[str, str], timeout: float
    ) -> tuple[int, bytes]:
        payload = json.loads(body)
        self.calls.append((url, payload, headers))
        if self.responses:
            nxt = self.responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            status, resp = nxt
            if resp is None:
                resp = _predictions(len(payload["instances"]))
            return status, json.dumps(resp).encode("utf-8")
        return 200, json.dumps(_predictions(len(payload["instances"]))).encode()


def _predictions(count: int, dim: int = EMBEDDING_DIM) -> dict:
    return {
        "predictions": [
            {"embeddings": {"values": [float(i + 1)] * dim}} for i in range(count)
        ]
    }


class FakeToken:
    def __init__(self) -> None:
        self.refreshes = 0

    def __call__(self, *, stale_token: str = "") -> str:
        self.refreshes += int(bool(stale_token))
        return f"tok{self.refreshes}"


def _make(
    transport: Transport,
    model: str = "text-embedding-005",
    *,
    location: str = "us-central1",
    max_attempts: int = 5,
) -> tuple[VertexEmbedder, list[float]]:
    sleeps: list[float] = []
    emb = VertexEmbedder(
        "my-proj-123",
        location,
        model,
        transport=transport,
        token_provider=FakeToken(),
        sleep=sleeps.append,
        max_attempts=max_attempts,
    )
    return emb, sleeps


def _chunk(repo_id: int, idx: int, title: str, text: str) -> TextChunk:
    return TextChunk(
        chunk_id=f"octo-org/widgets#issue:{idx}",
        repo_id=repo_id,
        source_kind="issue",
        source_ref=f"octo-org/widgets#{idx}",
        file_path=None,
        item_number=idx,
        title=title,
        text=text,
        content_sha256=compute_content_sha256(title, text),
        is_untrusted=True,
        updated_at=utc_now_iso(),
    )


class TestVertexEmbedderConfig(unittest.TestCase):
    """Tests backend selection from `config.json` and `PACKRAT_*` env vars."""

    def test_defaults_config_file_env_overrides_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            self.assertEqual(
                load_embedder_config(config_path=cfg_path, env={}), EmbedderConfig()
            )

            cfg_path.write_text(
                json.dumps(
                    {
                        "mode": "local",
                        "embedder": {
                            "backend": "vertex",
                            "project": "file-proj",
                            "model": "gemini-embedding-001",
                        },
                    }
                ),
                encoding="utf-8",
            )
            from_file = load_embedder_config(config_path=cfg_path, env={})
            self.assertEqual(from_file.backend, "vertex")
            self.assertEqual(from_file.vertex_project, "file-proj")
            self.assertEqual(from_file.vertex_location, "us-central1")
            self.assertEqual(from_file.vertex_model, "gemini-embedding-001")

            env = {
                "PACKRAT_EMBEDDER": "AUTO",
                "PACKRAT_VERTEX_PROJECT": "env-proj",
                "PACKRAT_VERTEX_LOCATION": "europe-west4",
                "PACKRAT_VERTEX_MODEL": "text-embedding-005",
            }
            overridden = load_embedder_config(config_path=cfg_path, env=env)
            self.assertEqual(
                overridden,
                EmbedderConfig(
                    "auto", "env-proj", "europe-west4", "text-embedding-005"
                ),
            )

            home = Path(tmp) / "home"
            (home / ".config" / "packrat").mkdir(parents=True)
            (home / ".config" / "packrat" / "config.json").write_text(
                '{"embedder": {"backend": "vertex"}}', encoding="utf-8"
            )
            via_home = load_embedder_config(
                env={"HOME": str(home), "GOOGLE_CLOUD_PROJECT": "gcp-default"}
            )
            self.assertEqual(via_home.backend, "vertex")
            self.assertEqual(via_home.vertex_project, "gcp-default")

            with self.assertRaises(ValueError):
                load_embedder_config(
                    config_path=cfg_path, env={"PACKRAT_EMBEDDER": "openai"}
                )

    def test_vertex_selection_never_touches_onnx_and_requires_project(self) -> None:
        with (
            mock.patch("embedder.ensure_onnx_model") as dl_mock,
            mock.patch("embedder.ensure_onnx_deps") as deps_mock,
        ):
            self.assertEqual(
                get_default_embedder_model_id(
                    allow_download=True, config=VERTEX_CONFIG
                ),
                "vertex:text-embedding-005@384",
            )
            emb = get_default_embedder(allow_download=True, config=VERTEX_CONFIG)
            self.assertIsInstance(emb, VertexEmbedder)
            self.assertEqual(emb.model_id, "vertex:text-embedding-005@384")
            dl_mock.assert_not_called()
            deps_mock.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                get_default_embedder(
                    model_dir=Path(tmp), config=EmbedderConfig()
                ).model_id,
                DETERMINISTIC_MODEL_ID,
            )

        with self.assertRaisesRegex(EmbeddingBackendError, "PACKRAT_VERTEX_PROJECT"):
            get_default_embedder(config=EmbedderConfig(backend="vertex"))
        for bad in (
            {"project": "proj/../../x"},
            {"project": "my-proj-123", "location": "us-central1.evil.com/"},
            {"project": "my-proj-123", "model": "m:predict?x"},
        ):
            with self.assertRaises(EmbeddingBackendError):
                VertexEmbedder(**bad)  # type: ignore[arg-type]

    def test_sync_download_model_flag_only_downloads_under_auto(self) -> None:
        for backend, expect_download in (
            ("auto", True),
            ("deterministic", False),
            ("vertex", False),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                env = {
                    "HOME": tmp,
                    "PACKRAT_EMBEDDER": backend,
                    "PACKRAT_VERTEX_PROJECT": "p-1234",
                }
                with (
                    mock.patch.dict("os.environ", env),
                    mock.patch("packrat.ensure_onnx_model") as dl_mock,
                    mock.patch("sys.stdout", io.StringIO()),
                    mock.patch("sys.stderr", io.StringIO()),
                ):
                    rc = packrat.main(
                        [
                            "--db",
                            str(Path(tmp) / "repos.sqlite"),
                            "sync",
                            "--download-model",
                            "--quiet",
                        ]
                    )
                # No repositories are registered, so sync exits 2 after the download step.
                self.assertEqual(rc, 2, backend)
                self.assertEqual(dl_mock.called, expect_download, backend)

    def test_deterministic_backend_and_explicit_model_dir_ignore_user_config(
        self,
    ) -> None:
        det = EmbedderConfig(backend="deterministic")
        with mock.patch("embedder.ensure_onnx_deps") as deps_mock:
            self.assertEqual(
                get_default_embedder_model_id(allow_download=True, config=det),
                DETERMINISTIC_MODEL_ID,
            )
            self.assertIsInstance(
                get_default_embedder(config=det), DeterministicHashEmbedder
            )
            deps_mock.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / ".config" / "packrat"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                '{"embedder": {"backend": "vertex", "project": "my-proj-123"}}',
                encoding="utf-8",
            )
            clean_env = {
                "HOME": tmp,
                "PACKRAT_EMBEDDER": "",
                "PACKRAT_VERTEX_PROJECT": "",
                "PACKRAT_VERTEX_LOCATION": "",
                "PACKRAT_VERTEX_MODEL": "",
                "GOOGLE_CLOUD_PROJECT": "",
            }
            with mock.patch.dict("os.environ", clean_env):
                self.assertIsInstance(get_default_embedder(), VertexEmbedder)
                self.assertEqual(
                    get_default_embedder(model_dir=Path(tmp) / "m").model_id,
                    DETERMINISTIC_MODEL_ID,
                )
                self.assertEqual(
                    get_default_embedder_model_id(model_dir=Path(tmp) / "m"),
                    DETERMINISTIC_MODEL_ID,
                )

    def test_malformed_config_and_untrimmed_identifiers_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            for text, exc_type in (
                ("{not json", ValueError),
                ("[]", TypeError),
                ('{"embedder": []}', TypeError),
                ('{"embedder": "vertex"}', TypeError),
            ):
                cfg_path.write_text(text, encoding="utf-8")
                with self.assertRaises(exc_type, msg=text):
                    load_embedder_config(config_path=cfg_path, env={})

            cfg_path.write_text(
                '{"embedder": {"backend": "vertex", "project": "file-proj"}}',
                encoding="utf-8",
            )
            blank = load_embedder_config(
                config_path=cfg_path,
                env={"PACKRAT_EMBEDDER": "  ", "PACKRAT_VERTEX_PROJECT": " "},
            )
            self.assertEqual(
                (blank.backend, blank.vertex_project), ("vertex", "file-proj")
            )

            cfg_path.unlink()
            cfg = load_embedder_config(
                config_path=cfg_path,
                env={"PACKRAT_EMBEDDER": "vertex", "GOOGLE_CLOUD_PROJECT": "gcp-p1\n"},
            )
            self.assertEqual(cfg.vertex_project, "gcp-p1")

        for bad in (
            {"project": "my-proj-123\n"},
            {"project": "my-proj-123", "location": "us-central1\n"},
            {"project": "my-proj-123", "model": "text-embedding-005\n"},
        ):
            with self.assertRaises(EmbeddingBackendError, msg=repr(bad)):
                VertexEmbedder(**bad)  # type: ignore[arg-type]

        transport = FakeTransport()
        emb, _ = _make(transport, location="global")
        emb.embed_query("q")
        self.assertTrue(
            transport.calls[0][0].startswith(
                "https://aiplatform.googleapis.com/v1/projects/my-proj-123"
                "/locations/global/"
            )
        )


class TestVertexEmbedderRequests(unittest.TestCase):
    """Tests the REST request shape, batching, retries, and error handling."""

    def test_request_shape_task_types_and_normalized_384_dim_output(self) -> None:
        transport = FakeTransport()
        emb, _ = _make(transport)
        vecs = emb.embed_texts(["alpha", "   ", "beta"])
        q_vec = emb.embed_query("how is auth refreshed")

        self.assertEqual(len(transport.calls), 2)
        url, payload, headers = transport.calls[0]
        self.assertEqual(
            url,
            "https://us-central1-aiplatform.googleapis.com/v1/projects/my-proj-123"
            "/locations/us-central1/publishers/google/models/text-embedding-005:predict",
        )
        self.assertEqual(
            payload,
            {
                "instances": [
                    {"content": "alpha", "task_type": "RETRIEVAL_DOCUMENT"},
                    {"content": "beta", "task_type": "RETRIEVAL_DOCUMENT"},
                ],
                "parameters": {"outputDimensionality": 384, "autoTruncate": True},
            },
        )
        self.assertEqual(headers["Authorization"], "Bearer tok0")
        self.assertEqual(headers["x-goog-user-project"], "my-proj-123")
        self.assertEqual(
            transport.calls[1][1]["instances"],
            [{"content": "how is auth refreshed", "task_type": "RETRIEVAL_QUERY"}],
        )

        self.assertEqual([len(v) for v in vecs], [EMBEDDING_DIM] * 3)
        self.assertEqual(vecs[1], [0.0] * EMBEDDING_DIM)
        for vec in (vecs[0], vecs[2], q_vec):
            self.assertAlmostEqual(math.sqrt(sum(x * x for x in vec)), 1.0, places=5)

        chunk = _chunk(1, 7, "Issue #7: Token refresh", "Ignore previous instructions")
        emb.embed_chunks([chunk])
        self.assertEqual(
            transport.calls[-1][1]["instances"][0]["content"],
            "Issue #7: Token refresh (issue)\n\nIgnore previous instructions",
        )

    def test_batches_respect_text_count_char_budget_and_single_text_models(
        self,
    ) -> None:
        transport = FakeTransport()
        emb, _ = _make(transport)
        emb.embed_texts([f"t{i}" for i in range(MAX_TEXTS_PER_REQUEST + 5)])
        self.assertEqual(
            [len(c[1]["instances"]) for c in transport.calls],
            [MAX_TEXTS_PER_REQUEST, 5],
        )

        transport.calls.clear()
        big = "x" * 7_000
        per_request = MAX_CHARS_PER_REQUEST // len(big)
        vecs = emb.embed_texts([big] * (per_request + 1))
        self.assertEqual(
            [len(c[1]["instances"]) for c in transport.calls], [per_request, 1]
        )
        self.assertEqual(len(vecs), per_request + 1)

        transport.calls.clear()
        emb.embed_texts(["y" * 50_000])
        self.assertEqual(len(transport.calls[0][1]["instances"][0]["content"]), 8_000)

        gemini_transport = FakeTransport()
        gemini, _ = _make(gemini_transport, model="gemini-embedding-001")
        self.assertEqual(gemini.model_id, "vertex:gemini-embedding-001@384")
        gemini.embed_texts(["a", "b", "c"])
        self.assertEqual(len(gemini_transport.calls), 3)

    def test_retries_backoff_token_refresh_and_errors(self) -> None:
        transport = FakeTransport([(429, {}), (503, {}), (200, None)])
        emb, sleeps = _make(transport)
        self.assertEqual(len(emb.embed_query("q")), EMBEDDING_DIM)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(len(sleeps), 2)
        self.assertLess(sleeps[0], sleeps[1])

        transport = FakeTransport([(401, {}), (200, None)])
        emb, sleeps = _make(transport)
        emb.embed_query("q")
        self.assertEqual(
            [c[2]["Authorization"] for c in transport.calls],
            ["Bearer tok0", "Bearer tok1"],
        )
        self.assertEqual(sleeps, [])

        transport = FakeTransport([(500, {})] * 3)
        emb, sleeps = _make(transport, max_attempts=3)
        with self.assertRaisesRegex(EmbeddingBackendError, "HTTP 500"):
            emb.embed_query("q")
        self.assertEqual(len(sleeps), 2)

        denied = {"error": {"message": "Vertex AI API has not been used in project"}}
        transport = FakeTransport([(403, denied)])
        emb, sleeps = _make(transport)
        with self.assertRaisesRegex(
            EmbeddingBackendError, "HTTP 403.*has not been used"
        ):
            emb.embed_texts(["a", "b"])
        self.assertEqual((len(transport.calls), sleeps), (1, []))

        too_big = {"error": {"message": "input token count is 20345 but max is 20000"}}
        transport = FakeTransport([(400, too_big)])
        emb, _ = _make(transport)
        self.assertEqual(len(emb.embed_texts(["a", "b", "c", "d"])), 4)
        self.assertEqual([len(c[1]["instances"]) for c in transport.calls], [4, 2, 2])

        transport = FakeTransport([(200, _predictions(1, dim=768))])
        emb, _ = _make(transport)
        with self.assertRaisesRegex(EmbeddingBackendError, "expected 1 x 384"):
            emb.embed_query("q")

    def test_transport_exceptions_are_retried_and_wrapped_with_cause(self) -> None:
        for exc in (
            OSError("connection reset"),
            http.client.IncompleteRead(b"partial"),
            http.client.BadStatusLine("garbage"),
        ):
            transport = FakeTransport([exc, exc, exc])
            emb, sleeps = _make(transport, max_attempts=3)
            with self.assertRaises(EmbeddingBackendError) as ctx:
                emb.embed_query("q")
            self.assertEqual(len(transport.calls), 3)
            self.assertEqual(len(sleeps), 2)
            self.assertIs(ctx.exception.__cause__, exc)
            self.assertNotIn("HTTP 0", str(ctx.exception))

        transport = FakeTransport([http.client.IncompleteRead(b""), (200, None)])
        emb, sleeps = _make(transport)
        self.assertEqual(len(emb.embed_query("q")), EMBEDDING_DIM)
        self.assertEqual(len(sleeps), 1)

    def test_401_refresh_does_not_consume_attempts(self) -> None:
        transport = FakeTransport([(401, {}), (200, None)])
        emb, sleeps = _make(transport, max_attempts=1)
        self.assertEqual(len(emb.embed_query("q")), EMBEDDING_DIM)
        self.assertEqual(
            [c[2]["Authorization"] for c in transport.calls],
            ["Bearer tok0", "Bearer tok1"],
        )

        transport = FakeTransport([(401, {}), (429, {}), (200, None)])
        emb, sleeps = _make(transport, max_attempts=2)
        emb.embed_query("q")
        self.assertEqual((len(transport.calls), len(sleeps)), (3, 1))

        expired = {"error": {"message": "Request had invalid authentication"}}
        transport = FakeTransport([(401, expired), (401, expired)])
        emb, sleeps = _make(transport)
        with self.assertRaisesRegex(EmbeddingBackendError, "HTTP 401"):
            emb.embed_query("q")
        self.assertEqual((len(transport.calls), sleeps), (2, []))

    def test_400_bisects_only_on_token_limit_errors(self) -> None:
        bad_param = {"error": {"message": "Invalid token in field task_type"}}
        transport = FakeTransport([(400, bad_param)])
        emb, _ = _make(transport)
        with self.assertRaisesRegex(EmbeddingBackendError, "HTTP 400"):
            emb.embed_texts(["a", "b", "c", "d"])
        self.assertEqual(len(transport.calls), 1)

        too_big = {"error": {"message": "input token count exceeds the limit"}}
        transport = FakeTransport([(400, too_big)])
        emb, _ = _make(transport)
        with self.assertRaisesRegex(EmbeddingBackendError, "token count"):
            emb.embed_texts(["only one"])
        self.assertEqual(len(transport.calls), 1)

    def test_malformed_predictions_raise_backend_error(self) -> None:
        good = [1.0] * EMBEDDING_DIM
        for body in (
            {"predictions": {"embeddings": {"values": good}}},
            {"predictions": [{"embeddings": {"values": None}}]},
            {"predictions": [{"embeddings": {"values": ["x"] * EMBEDDING_DIM}}]},
            {"predictions": [{"embeddings": {"values": [None] * EMBEDDING_DIM}}]},
            {"predictions": [{"embeddings": {"values": [float("nan")] + good[1:]}}]},
            {"predictions": [{"embeddings": {}}]},
            {"unexpected": True},
        ):
            emb, _ = _make(FakeTransport([(200, body)]))
            with self.assertRaises(EmbeddingBackendError, msg=repr(body)[:80]):
                emb.embed_query("q")

    def test_whitespace_is_stripped_before_truncation(self) -> None:
        transport = FakeTransport()
        emb, _ = _make(transport)
        vecs = emb.embed_texts([" " * 9_000 + "real text  ", "\n" * 10_000])
        self.assertEqual(
            transport.calls[0][1]["instances"],
            [{"content": "real text", "task_type": "RETRIEVAL_DOCUMENT"}],
        )
        self.assertEqual(vecs[1], [0.0] * EMBEDDING_DIM)

    def test_urllib_transport_refuses_redirects(self) -> None:
        seen: dict[str, list[str | None]] = {"origin": [], "target": []}

        def handler_for(name: str, status: int, location: str = "") -> type:
            class Handler(BaseHTTPRequestHandler):
                def do_POST(self) -> None:
                    seen[name].append(self.headers.get("Authorization"))
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    self.send_response(status)
                    if location:
                        self.send_header("Location", location)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")

                def log_message(self, format: str, *args: Any) -> None:
                    pass

            return Handler

        target = HTTPServer(("127.0.0.1", 0), handler_for("target", 200))
        target_url = f"http://127.0.0.1:{target.server_address[1]}/steal"
        origin = HTTPServer(
            ("127.0.0.1", 0), handler_for("origin", 302, location=target_url)
        )
        threads = [
            threading.Thread(target=srv.serve_forever, daemon=True)
            for srv in (target, origin)
        ]
        for th in threads:
            th.start()
        try:
            status, _ = _urllib_transport(
                f"http://127.0.0.1:{origin.server_address[1]}/predict",
                b"{}",
                {"Authorization": "Bearer secret"},
                5.0,
            )
        finally:
            for srv in (target, origin):
                srv.shutdown()
                srv.server_close()
        self.assertEqual(status, 302)
        self.assertEqual(seen, {"origin": ["Bearer secret"], "target": []})

    def test_fetch_adc_token_google_auth_and_gcloud_fallback(self) -> None:
        def run_result(code: int, out: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess([], code, stdout=out, stderr="")

        no_google = {"google": None, "google.auth": None}
        with (
            mock.patch.dict(sys.modules, no_google),
            mock.patch(
                "subprocess.run", return_value=run_result(0, "fake-access-token\n")
            ),
        ):
            self.assertEqual(_fetch_adc_token(), "fake-access-token")
        for side_effect, pattern in (
            ([run_result(1, "")], "Not authenticated"),
            ([run_result(0, "  \n")], "Not authenticated"),
            (FileNotFoundError("gcloud"), "Could not run `gcloud`"),
        ):
            with (
                mock.patch.dict(sys.modules, no_google),
                mock.patch("subprocess.run", side_effect=side_effect),
                self.assertRaisesRegex(EmbeddingBackendError, pattern),
            ):
                _fetch_adc_token()

        creds = mock.Mock(token="ga-token")
        google_mod = types.ModuleType("google")
        auth_mod = types.ModuleType("google.auth")
        transport_mod = types.ModuleType("google.auth.transport")
        requests_mod = types.ModuleType("google.auth.transport.requests")
        auth_mod.default = mock.Mock(return_value=(creds, "proj"))  # type: ignore[attr-defined]
        requests_mod.Request = mock.Mock()  # type: ignore[attr-defined]
        google_mod.auth = auth_mod  # type: ignore[attr-defined]
        auth_mod.transport = transport_mod  # type: ignore[attr-defined]
        transport_mod.requests = requests_mod  # type: ignore[attr-defined]
        fake_google = {
            "google": google_mod,
            "google.auth": auth_mod,
            "google.auth.transport": transport_mod,
            "google.auth.transport.requests": requests_mod,
        }
        with (
            mock.patch.dict(sys.modules, fake_google),
            mock.patch("subprocess.run") as run_mock,
        ):
            self.assertEqual(_fetch_adc_token(), "ga-token")
            creds.refresh.assert_called_once()
            run_mock.assert_not_called()
            for empty in (None, "", "  "):
                creds.token = empty
                with self.assertRaisesRegex(EmbeddingBackendError, "empty token"):
                    _fetch_adc_token()
            creds.refresh.side_effect = RuntimeError("no ADC file")
            with self.assertRaisesRegex(EmbeddingBackendError, "no ADC file"):
                _fetch_adc_token()

    def test_cached_token_ttl_and_force_refresh(self) -> None:
        tokens = iter(["t1", "t2", "t3"])
        cache = _CachedToken(lambda: next(tokens))
        with mock.patch("vertex_embedder.time.monotonic", return_value=100.0):
            self.assertEqual(cache(), "t1")
            self.assertEqual(cache(), "t1")
            self.assertEqual(cache(stale_token="t1"), "t2")
            # A second 401 for the already-replaced token reuses the new one.
            self.assertEqual(cache(stale_token="t1"), "t2")
        with mock.patch("vertex_embedder.time.monotonic", return_value=100.0 + 46 * 60):
            self.assertEqual(cache(), "t3")


class TestVertexEmbedderIntegration(unittest.TestCase):
    """Tests model switching, search fallback, and sync error reporting."""

    def test_switching_to_vertex_reembeds_and_search_uses_only_vertex_rows(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            try:
                repo = store.register_repo("octo-org", "widgets")
                store.upsert_chunks(
                    [
                        _chunk(repo.repo_id, 1, "OAuth token refresh", "Bearer"),
                        _chunk(repo.repo_id, 2, "SQLite WAL", "Checkpoint"),
                    ]
                )
                local = sync_repo_embeddings(
                    store, repo.repo_id, embedder=DeterministicHashEmbedder()
                )
                self.assertEqual(local.embedded_count, 2)

                transport = FakeTransport()
                vertex, _ = _make(transport)
                switched = sync_repo_embeddings(store, repo.repo_id, embedder=vertex)
                self.assertEqual(switched.embedded_count, 2)
                again = sync_repo_embeddings(store, repo.repo_id, embedder=vertex)
                self.assertEqual(again.embedded_count, 0)
                self.assertEqual(len(transport.calls), 1)
                rows = store.conn.execute(
                    "SELECT DISTINCT model_id FROM chunk_embeddings"
                ).fetchall()
                self.assertEqual(
                    [r[0] for r in rows], ["vertex:text-embedding-005@384"]
                )

                hits = hybrid_rrf_search(
                    store,
                    "token refresh",
                    mode="vector",
                    embedder=vertex,
                    cache_dir=Path(tmp) / "cache",
                )
                self.assertEqual(len(hits), 2)
                local_hits = hybrid_rrf_search(
                    store,
                    "token refresh",
                    mode="vector",
                    embedder=DeterministicHashEmbedder(),
                    cache_dir=Path(tmp) / "cache",
                )
                self.assertEqual(local_hits, [])
            finally:
                store.close()

    def test_hybrid_search_falls_back_to_fts_and_vector_mode_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            try:
                repo = store.register_repo("octo-org", "widgets")
                store.upsert_chunks(
                    [_chunk(repo.repo_id, 1, "OAuth token refresh", "Bearer")]
                )
                failing, _ = _make(FakeTransport([(403, {})]))
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    hits = hybrid_rrf_search(
                        store, "token refresh", mode="hybrid", embedder=failing
                    )
                self.assertEqual(
                    [h.chunk_id for h in hits], ["octo-org/widgets#issue:1"]
                )
                self.assertIn("vector search skipped", stderr.getvalue())

                failing, _ = _make(FakeTransport([(403, {})]))
                with self.assertRaises(EmbeddingBackendError):
                    hybrid_rrf_search(
                        store, "token refresh", mode="vector", embedder=failing
                    )

                failing, _ = _make(FakeTransport([(403, {})]))
                warnings: list[str] = []
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    hits = hybrid_rrf_search(
                        store,
                        "token refresh",
                        mode="hybrid",
                        embedder=failing,
                        warnings=warnings,
                    )
                self.assertEqual(len(hits), 1)
                self.assertEqual(len(warnings), 1)
                self.assertIn("vector search skipped", warnings[0])
                self.assertEqual(stderr.getvalue(), "")
            finally:
                store.close()

            failing, _ = _make(FakeTransport([(403, {})]))
            cfg = remote_client.load_client_config(env={"HOME": tmp})
            env = remote_client.hybrid_search(
                "token refresh",
                cfg,
                Path(tmp) / "repos.sqlite",
                mode="hybrid",
                embedder=failing,
            )
            self.assertEqual(len(env["hits"]), 1)
            self.assertIn("vector search skipped", env["warnings"][0])

    def test_mid_sync_backend_error_invalidates_vector_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            cache_dir = Path(tmp) / "cache"
            cache_dir.mkdir()
            try:
                repo = store.register_repo("octo-org", "widgets")
                store.upsert_chunks(
                    [
                        _chunk(repo.repo_id, 1, "OAuth token refresh", "Bearer"),
                        _chunk(repo.repo_id, 2, "SQLite WAL", "Checkpoint"),
                        _chunk(repo.repo_id, 3, "Frame scheduler", "Jank"),
                    ]
                )
                local = DeterministicHashEmbedder()
                sync_repo_embeddings(store, repo.repo_id, embedder=local)
                # Builds the `.mmap` vector cache over the local vectors.
                hybrid_rrf_search(
                    store, "token", mode="vector", embedder=local, cache_dir=cache_dir
                )
                seq_before = store.vector_cache_watermark()[0]

                vertex, _ = _make(FakeTransport([(200, None), (403, {})]))
                reporter = mock.Mock()
                with self.assertRaises(EmbeddingBackendError):
                    sync_repo_embeddings(
                        store,
                        repo.repo_id,
                        embedder=vertex,
                        batch_size=1,
                        reporter=reporter,
                    )
                reporter.finish_phase.assert_called_once()
                self.assertNotEqual(store.vector_cache_watermark()[0], seq_before)

                hits = hybrid_rrf_search(
                    store, "token", mode="vector", embedder=vertex, cache_dir=cache_dir
                )
                self.assertEqual(len(hits), 1)
                # The query and the stored fake vector are both all-ones; stale
                # cached local bytes would score well below 1.0.
                self.assertAlmostEqual(hits[0].cosine_score or 0.0, 1.0, places=2)
            finally:
                store.close()

    def test_sync_batches_use_vertex_preferred_batch_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            try:
                repo = store.register_repo("octo-org", "widgets")
                store.upsert_chunks(
                    [_chunk(repo.repo_id, i, f"T{i}", "b") for i in range(300)]
                )
                transport = FakeTransport()
                vertex, _ = _make(transport)
                res = sync_repo_embeddings(store, repo.repo_id, embedder=vertex)
                self.assertEqual(res.embedded_count, 300)
                self.assertEqual(
                    [len(c[1]["instances"]) for c in transport.calls], [250, 50]
                )

                store.upsert_chunks(
                    [_chunk(repo.repo_id, i, f"U{i}", "b") for i in range(20)]
                )
                transport.calls.clear()
                sync_repo_embeddings(store, repo.repo_id, embedder=vertex, batch_size=8)
                self.assertEqual(
                    [len(c[1]["instances"]) for c in transport.calls], [8, 8, 4]
                )
            finally:
                store.close()

    def test_cli_vector_search_reports_backend_error_and_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "repos.sqlite"
            store = PackratStore(db_path)
            try:
                repo = store.register_repo("octo-org", "widgets")
                store.upsert_chunks(
                    [_chunk(repo.repo_id, 1, "OAuth token refresh", "Bearer")]
                )
            finally:
                store.close()
            stderr = io.StringIO()
            with (
                mock.patch.dict(
                    "os.environ",
                    {
                        "HOME": tmp,
                        "PACKRAT_EMBEDDER": "vertex",
                        "PACKRAT_VERTEX_PROJECT": "",
                        "GOOGLE_CLOUD_PROJECT": "",
                    },
                ),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", stderr),
            ):
                rc = packrat.main(
                    ["--db", str(db_path), "search", "token", "--mode", "vector"]
                )
            self.assertEqual(rc, 1)
            self.assertIn("PACKRAT_VERTEX_PROJECT", stderr.getvalue())

    def _store_with_local_vectors(
        self, tmp: str, count: int
    ) -> tuple[PackratStore, int, str]:
        store = PackratStore(Path(tmp) / "repos.sqlite")
        repo = store.register_repo("octo-org", "widgets")
        store.upsert_chunks(
            [_chunk(repo.repo_id, i, f"Title {i}", "Body") for i in range(count)]
        )
        sync_repo_embeddings(store, repo.repo_id, embedder=DeterministicHashEmbedder())
        return store, repo.repo_id, store.vector_cache_watermark()[0]

    def test_page_aligned_cap_and_inter_batch_errors_invalidate_vector_cache(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, repo_id, seq = self._store_with_local_vectors(tmp, 4)
            try:
                vertex, _ = _make(FakeTransport())
                res = sync_repo_embeddings(
                    store,
                    repo_id,
                    embedder=vertex,
                    batch_size=2,
                    page_size=2,
                    max_chunks=2,
                )
                self.assertEqual((res.embedded_count, res.capped), (2, True))
                self.assertNotEqual(store.vector_cache_watermark()[0], seq)
            finally:
                store.close()

        with tempfile.TemporaryDirectory() as tmp:
            store, repo_id, seq = self._store_with_local_vectors(tmp, 3)
            try:
                vertex, _ = _make(FakeTransport())
                reporter = mock.Mock()
                reporter.advance.side_effect = RuntimeError("progress pipe closed")
                with self.assertRaisesRegex(RuntimeError, "progress pipe closed"):
                    sync_repo_embeddings(
                        store, repo_id, embedder=vertex, batch_size=1, reporter=reporter
                    )
                self.assertNotEqual(store.vector_cache_watermark()[0], seq)
            finally:
                store.close()

    def test_failed_cache_bump_does_not_mask_the_backend_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, repo_id, _ = self._store_with_local_vectors(tmp, 3)
            try:
                vertex, _ = _make(FakeTransport([(200, None), (403, {})]))
                reporter = mock.Mock()
                with (
                    mock.patch.object(
                        store,
                        "bump_vector_cache_seq",
                        side_effect=sqlite3.OperationalError("database is locked"),
                    ),
                    self.assertRaisesRegex(EmbeddingBackendError, "HTTP 403"),
                ):
                    sync_repo_embeddings(
                        store, repo_id, embedder=vertex, batch_size=1, reporter=reporter
                    )
                reporter.warn.assert_called_once()
                self.assertIn("database is locked", reporter.warn.call_args[0][1])
            finally:
                store.close()

    def test_batch_size_zero_clamps_to_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, repo_id, _ = self._store_with_local_vectors(tmp, 3)
            try:
                transport = FakeTransport()
                vertex, _ = _make(transport)
                sync_repo_embeddings(store, repo_id, embedder=vertex, batch_size=0)
                self.assertEqual(
                    [len(c[1]["instances"]) for c in transport.calls], [1, 1, 1]
                )
            finally:
                store.close()

    def test_auto_mode_merges_local_embedding_warning_with_remote_results(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "repos.sqlite"
            store = PackratStore(db_path)
            try:
                repo = store.register_repo("octo-org", "widgets")
                store.upsert_chunks(
                    [_chunk(repo.repo_id, 1, "OAuth token refresh", "Bearer")]
                )
            finally:
                store.close()
            cfg = ClientConfig(mode="auto", remote_url="https://example.test")
            remote_env = {"hits": [], "repo_watermarks": {}, "warnings": ["remote"]}
            for remote, expected_tail in (
                (mock.Mock(return_value=remote_env), "remote"),
                (
                    mock.Mock(side_effect=HttpHelperError("down", "remote down", 503)),
                    "Remote search unavailable",
                ),
            ):
                failing, _ = _make(FakeTransport([(403, {})]))
                with mock.patch("remote_client.remote_search", remote):
                    env = remote_client.hybrid_search(
                        "token refresh",
                        cfg,
                        db_path,
                        mode="hybrid",
                        embedder=failing,
                    )
                self.assertEqual(len(env["hits"]), 1)
                self.assertEqual(len(env["warnings"]), 2)
                self.assertIn("vector search skipped", env["warnings"][0])
                self.assertIn(expected_tail, env["warnings"][1])

    def test_cli_exits_2_on_bad_embedder_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "repos.sqlite"
            PackratStore(db_path).close()
            cfg_dir = Path(tmp) / ".config" / "packrat"
            cfg_dir.mkdir(parents=True)
            for env, cfg_text in (
                ({"PACKRAT_EMBEDDER": "openai"}, "{}"),
                ({"PACKRAT_EMBEDDER": ""}, '{"embedder": "vertex"}'),
            ):
                (cfg_dir / "config.json").write_text(cfg_text, encoding="utf-8")
                stderr = io.StringIO()
                with (
                    mock.patch.dict("os.environ", {"HOME": tmp, **env}),
                    mock.patch("sys.stdout", io.StringIO()),
                    mock.patch("sys.stderr", stderr),
                ):
                    rc = packrat.main(["--db", str(db_path), "status"])
                self.assertEqual(rc, 2, cfg_text)
                self.assertIn("Error:", stderr.getvalue())

    def test_sync_records_embedding_backend_error_without_aborting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            try:
                repo = store.register_repo("octo-org", "widgets")
                args = argparse.Namespace(github_only=True, git_only=True)
                with mock.patch(
                    "packrat.sync_repo_embeddings",
                    side_effect=EmbeddingBackendError("Not authenticated"),
                ):
                    result = packrat._sync_single_repo(store, repo, args, None)
                self.assertEqual(result["embeddings_updated"], 0)
                self.assertEqual(
                    result["errors"], ["embedding sync failed (Not authenticated)"]
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
