#!/usr/bin/env python3
"""Local resident embedding service for Agent Memory semantic retrieval.

Why this exists
---------------
Loading a sentence-transformers model costs far more than using it. Measured on
this machine (RTX 4070, Qwen3-Embedding-0.6B):

    import torch + sentence_transformers   ~12.7s
    model load (1.2GB)                      ~4.0s
    encode one query                        ~0.11s
    vector search (k=50)                    ~0.03s

So ~99% of a cold query is process startup, not work. A resident process keeps
the model in memory and answers in ~0.2s end to end.

Design contract
---------------
This service is a **pure accelerator, never a dependency**:

* Clients must fall back to in-process embedding when the service is absent,
  slow, or returns anything unexpected.
* Nothing here owns durable state. The vector store and SQLite ledger stay the
  source of truth, and are only touched by agent_memory_zvec_index.py.
* A stale/partial socket file is never trusted: the client always verifies with
  a real request before relying on it.

Transport is a newline-delimited JSON request/response over a local socket.
On Windows AF_UNIX is available (Win10 1803+); we fall back to TCP loopback on
older builds so the service still works rather than silently disappearing.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import re
import signal
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
SEARCH_CAPABILITIES = ["embed_query", "embed_documents", "search"]
# A single request is small; refuse to buffer anything absurd so a broken or
# hostile peer cannot make the daemon allocate without bound.
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_TEXTS_PER_REQUEST = 512
MAX_TEXT_CHARS = 100_000

# Keep this in sync with CHUNK_MAX_CHARS (1400 chars ~ 700-900 CJK tokens).
# Raising it re-introduces the quadratic attention blow-up described below.
MAX_SEQ_LENGTH = int(os.environ.get("AGENT_MEMORY_MAX_SEQ_LENGTH", "1024"))
DEFAULT_IDLE_TIMEOUT_SECONDS = 1800
DEFAULT_MAX_REQUESTS = 0  # 0 = unlimited


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _log(message: str) -> None:
    """Structured, content-free logging.

    Never log query text or document text: the memory vault is private and these
    logs live outside the vault's own privacy boundary.
    """

    print(f"{_utc_now()} {message}", flush=True)


class EmbeddingBackend:
    """Owns the loaded model and turns text into normalised vectors."""

    def __init__(self, model: str, device: str, embedding_dim: int, require_local: bool) -> None:
        self.model_name = model
        self.device = device
        self.embedding_dim = embedding_dim
        self.require_local = require_local
        self._model: Any | None = None
        self._lock = threading.Lock()
        self._effective_device = "unloaded"

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            started = time.monotonic()
            os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
            os.environ.setdefault("TQDM_DISABLE", "1")
            if self.require_local:
                os.environ.setdefault("HF_HUB_OFFLINE", "1")
                os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
            try:
                import numpy  # noqa: F401  (fail fast with a clear message)
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise RuntimeError(f"embedding_dependencies_missing: {exc}") from exc

            kwargs: dict[str, object] = {"device": self.device}
            if self.require_local:
                model_path = Path(self.model_name).expanduser().resolve()
                if not model_path.is_dir():
                    raise RuntimeError(f"managed_local_model_missing path={model_path}")
                kwargs["local_files_only"] = True
            try:
                self._model = SentenceTransformer(self.model_name, **kwargs)
            except Exception as exc:  # noqa: BLE001 - surface load failure verbatim
                detail = re.sub(r"\s+", " ", str(exc)).strip()[:500]
                raise RuntimeError(f"embedding_model_load_failed detail={detail}") from exc

            # Cap the sequence length. Qwen3-Embedding advertises 32768 tokens,
            # but attention cost grows quadratically: one 15000-char input took
            # 83s at 32768 vs 0.16s at 1024 (measured on this RTX 4070). Chunks
            # are capped at CHUNK_MAX_CHARS=1400 (~700-900 CJK tokens), so 1024
            # covers every real chunk while keeping pathological inputs cheap.
            # Without this, indexing the vault took ~4 minutes instead of ~10s.
            try:
                self._model.max_seq_length = MAX_SEQ_LENGTH
            except Exception:  # noqa: BLE001 - not all models expose it
                pass

            # Record what we actually got. If CUDA was requested but unavailable,
            # sentence-transformers silently degrades to CPU; surfacing that is
            # the difference between "slow but working" and a silent 70x cliff.
            actual = getattr(self._model, "device", None)
            self._effective_device = str(actual) if actual is not None else self.device
            _log(
                "model_loaded "
                f"device_requested={self.device} device_effective={self._effective_device} "
                f"dim={self.embedding_dim} elapsed_ms={int((time.monotonic() - started) * 1000)}"
            )

    def _normalise(self, raw: Any, expected: int) -> list[list[float]]:
        import numpy as np

        array = np.asarray(raw, dtype="float32")
        if array.ndim == 1:
            array = array.reshape(1, -1)
        if array.ndim != 2:
            raise RuntimeError(f"bad_vector_shape shape={array.shape}")
        if array.shape[0] != expected:
            raise RuntimeError(f"embedding_count_mismatch expected={expected} actual={array.shape[0]}")
        if array.shape[1] != self.embedding_dim:
            raise RuntimeError(
                f"embedding_dim_mismatch expected={self.embedding_dim} actual={array.shape[1]}"
            )
        norms = np.linalg.norm(array, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        array = array / norms
        return array.tolist()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.load()
        model = self._model
        assert model is not None
        # encode_document applies the model's configured document prompt (empty
        # for Qwen3-Embedding), keeping the asymmetry with queries intact.
        if hasattr(model, "encode_document"):
            raw = model.encode_document(texts, show_progress_bar=False)
        else:
            raw = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
        return self._normalise(raw, len(texts))

    def embed_query(self, query: str) -> list[float]:
        self.load()
        model = self._model
        assert model is not None
        # encode_query injects the model's built-in instruction prefix. For
        # Qwen3-Embedding that prefix is worth ~3 hit@1 points out of 30 on the
        # local benchmark, so it must not be bypassed with a bare encode().
        if hasattr(model, "encode_query"):
            raw = model.encode_query(query, show_progress_bar=False)
        else:
            raw = model.encode([query], normalize_embeddings=True, show_progress_bar=False)
        return self._normalise(raw, 1)[0]


def _recv_line(conn: socket.socket) -> bytes | None:
    buffer = bytearray()
    while True:
        try:
            chunk = conn.recv(65536)
        except (ConnectionResetError, OSError):
            return None
        if not chunk:
            return None if not buffer else bytes(buffer)
        buffer.extend(chunk)
        if len(buffer) > MAX_REQUEST_BYTES:
            raise ValueError("request_too_large")
        if b"\n" in chunk:
            return bytes(buffer).split(b"\n", 1)[0]
        if b"\n" in buffer:
            return bytes(buffer).split(b"\n", 1)[0]


def handle_request(backend: EmbeddingBackend, request: dict[str, Any]) -> dict[str, Any]:
    op = request.get("op")

    if op == "ping":
        return {
            "ok": True,
            "protocol": PROTOCOL_VERSION,
            "model": backend.model_name,
            "device": backend._effective_device,
            "dim": backend.embedding_dim,
            "loaded": backend._model is not None,
            "capabilities": list(SEARCH_CAPABILITIES),
        }

    if op == "stats":
        return {
            "ok": True,
            "protocol": PROTOCOL_VERSION,
            "model": backend.model_name,
            "device": backend._effective_device,
            "dim": backend.embedding_dim,
            "loaded": backend._model is not None,
            "capabilities": list(SEARCH_CAPABILITIES),
        }

    if op == "embed_query":
        query = request.get("query")
        if not isinstance(query, str) or not query.strip():
            return {"ok": False, "error": "query_missing"}
        if len(query) > MAX_TEXT_CHARS:
            return {"ok": False, "error": "query_too_long"}
        vector = backend.embed_query(query)
        return {"ok": True, "vector": vector, "dim": len(vector)}

    if op == "embed_documents":
        texts = request.get("texts")
        if not isinstance(texts, list) or not texts:
            return {"ok": False, "error": "texts_missing"}
        if len(texts) > MAX_TEXTS_PER_REQUEST:
            return {"ok": False, "error": "too_many_texts"}
        if not all(isinstance(item, str) for item in texts):
            return {"ok": False, "error": "texts_must_be_strings"}
        if any(len(item) > MAX_TEXT_CHARS for item in texts):
            return {"ok": False, "error": "text_too_long"}
        vectors = backend.embed_documents(texts)
        return {"ok": True, "vectors": vectors, "dim": len(vectors[0]) if vectors else 0}

    if op == "shutdown":
        return {"ok": True, "shutdown": True}

    if op == "search":
        return _handle_search(backend, request)

    return {"ok": False, "error": "unknown_op"}


def _load_search_modules() -> tuple[Any, Any]:
    """Import the search/vector modules lazily inside the daemon process."""
    script_root = str(Path(__file__).resolve().parent)
    if script_root not in sys.path:
        sys.path.insert(0, script_root)
    import agent_memory_search as search_mod  # noqa: PLC0415
    import agent_memory_zvec_index as zvec_index_mod  # noqa: PLC0415

    return search_mod, zvec_index_mod


def _norm_scope_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(str(Path(value).expanduser().resolve())))


def _query_zvec_once(
    zvec_index_mod: Any,
    collection_path: Path,
    query_embedding: list[float],
    topk: int,
    lock_timeout: float = 5.0,
) -> list[tuple[str, float]]:
    """Run one read-only Zvec query under the cross-process lock.

    ``zvec.Collection`` has no ``close()``; the native handle is released only
    when the object is collected. Dropping the reference and forcing a GC pass
    *inside* the lock guarantees no LOCK/file handle outlives the critical
    section (otherwise the next writer would block or fail).
    """
    import zvec  # type: ignore[import-not-found]

    scored: list[tuple[str, float]] = []
    with zvec_index_mod.zvec_lock(exclusive=True, timeout=lock_timeout):
        collection: Any = None
        try:
            option_cls = getattr(zvec, "CollectionOption", None)
            if option_cls is not None:
                collection = zvec.open(
                    path=str(collection_path),
                    option=option_cls(read_only=True),
                )
            else:
                collection = zvec.open(path=str(collection_path))
            results = collection.query(
                queries=zvec.Query(field_name="embedding", vector=query_embedding),
                topk=max(topk, 1),
            )
            scored = [(str(item.id), float(item.score)) for item in results]
        finally:
            collection = None
            gc.collect()
    return scored


def _search_invalid(reason: str) -> dict[str, Any]:
    return {"ok": False, "error": "invalid_argument", "detail": reason}


def _handle_search(backend: EmbeddingBackend, request: dict[str, Any]) -> dict[str, Any]:
    """Read-only search executed inside the daemon.

    Never migrates the SQLite schema, never writes ``memory_search_log`` and
    never logs the query, paths or excerpts. Only the daemon's configured
    state DB and vector collection can be searched; clients cannot point the
    daemon at arbitrary files.
    """
    query = request.get("query")
    if not isinstance(query, str) or not query.strip():
        return {"ok": False, "error": "query_missing"}
    if len(query) > MAX_TEXT_CHARS:
        return {"ok": False, "error": "query_too_long"}

    limit = request.get("limit", 5)
    if isinstance(limit, bool) or not isinstance(limit, int):
        return _search_invalid("limit")
    if limit < 1 or limit > 50:
        return _search_invalid("limit")

    zvec_max_distance = request.get("zvec_max_distance", 0.72)
    if isinstance(zvec_max_distance, bool) or not isinstance(zvec_max_distance, (int, float)):
        return _search_invalid("zvec_max_distance")
    zvec_max_distance = float(zvec_max_distance)
    if not math.isfinite(zvec_max_distance) or zvec_max_distance <= 0:
        return _search_invalid("zvec_max_distance")

    string_fields = (
        "track",
        "memory_type",
        "project_id",
        "current_project",
        "as_of",
        "user_id",
        "agent_id",
        "agent_scope",
        "app_id",
        "session_id",
        "status",
    )
    values: dict[str, str] = {}
    for field in string_fields:
        if field in request:
            value = request[field]
            if not isinstance(value, str):
                return _search_invalid(field)
        else:
            value = ""
        values[field] = value

    bool_fields = ("has_open_loop", "include_inactive", "include_supporting", "cross_project")
    flags: dict[str, bool] = {}
    for field in bool_fields:
        if field in request:
            value = request[field]
            if not isinstance(value, bool):
                return _search_invalid(field)
        else:
            value = False
        flags[field] = value

    if flags["cross_project"] and not values["current_project"].strip():
        return _search_invalid("cross_project_requires_current_project")

    search_mod, zvec_index_mod = _load_search_modules()

    if values["as_of"]:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", values["as_of"]):
            return _search_invalid("as_of")
        if search_mod.parsed_date(values["as_of"]) is None:
            return _search_invalid("as_of")
    if values["agent_scope"] and values["agent_scope"] not in search_mod.scope_names():
        return _search_invalid("agent_scope")

    for key, expected_path in (
        ("expected_state_db", str(search_mod.STATE_DB)),
        ("expected_collection_path", str(zvec_index_mod.DEFAULT_COLLECTION_PATH)),
    ):
        if key not in request or request[key] in (None, ""):
            continue
        raw_expected = request[key]
        if not isinstance(raw_expected, str):
            return _search_invalid(key)
        if _norm_scope_path(raw_expected) != _norm_scope_path(expected_path):
            return {"ok": False, "error": "scope_mismatch"}

    args = argparse.Namespace(
        query=query,
        limit=limit,
        no_zvec=False,
        force_rg=False,
        no_log=True,
        zvec_timeout=10,
        zvec_max_distance=zvec_max_distance,
        rg_timeout=15,
        track=values["track"],
        memory_type=values["memory_type"],
        project_id=values["project_id"],
        current_project=values["current_project"],
        cross_project=flags["cross_project"],
        as_of=values["as_of"],
        user_id=values["user_id"],
        agent_id=values["agent_id"],
        agent_scope=values["agent_scope"],
        app_id=values["app_id"],
        session_id=values["session_id"],
        status=values["status"],
        has_open_loop=flags["has_open_loop"],
        include_inactive=flags["include_inactive"],
        include_supporting=flags["include_supporting"],
    )

    warnings: list[str] = []
    sqlite_rows: list[Any] = []
    sqlite_warnings: list[str] = []
    embedding: Any = None
    embed_error = ""

    with ThreadPoolExecutor(max_workers=2) as executor:
        sqlite_future = executor.submit(search_mod.sqlite_search, args)
        embed_future = executor.submit(backend.embed_query, query)
        try:
            sqlite_rows, sqlite_warnings = sqlite_future.result()
        except Exception as exc:  # noqa: BLE001 - never kill the daemon
            sqlite_rows, sqlite_warnings = [], [f"sqlite search failed: {exc}"]
        try:
            embedding = embed_future.result()
        except Exception as exc:  # noqa: BLE001
            embedding = None
            embed_error = str(exc)

    zvec_rows: list[Any] = []
    zvec_warnings: list[str] = []
    collection_path = zvec_index_mod.DEFAULT_COLLECTION_PATH
    if embedding is None:
        zvec_warnings.append(f"zvec search failed: {embed_error or 'embedding unavailable'}")
    elif not isinstance(embedding, (list, tuple)) or len(embedding) != backend.embedding_dim:
        zvec_warnings.append("zvec search failed: embedding_dim_mismatch")
    elif not collection_path.exists():
        zvec_warnings.append(f"zvec collection missing: {collection_path}")
    else:
        try:
            cand_limit = search_mod.backend_candidate_limit(args)
            topk = max(cand_limit * 12, cand_limit)
            scored_ids = _query_zvec_once(
                zvec_index_mod,
                collection_path,
                [float(value) for value in embedding],
                topk,
            )
            if scored_ids:
                with search_mod.connect(read_only=True) as conn:
                    raw_rows = zvec_index_mod.vector_rows(conn, scored_ids, args.query)[: max(cand_limit, 1)]
                    zvec_rows = search_mod.build_zvec_search_results(raw_rows, args, conn)
        except Exception as exc:  # noqa: BLE001 - degrade to SQLite results
            zvec_rows = []
            zvec_warnings.append(f"zvec search failed: {exc}")

    warnings.extend(sqlite_warnings)
    warnings.extend(zvec_warnings)

    rows = search_mod.merge_results([sqlite_rows, zvec_rows])
    rows = [row for row in rows if search_mod.result_matches_filters(row, args)]
    for row in rows:
        search_mod.annotate_result_policy(row, args)
    rows = rows[: args.limit]

    sqlite_ok = bool(sqlite_rows) or not sqlite_warnings
    zvec_ok = bool(zvec_rows) or not zvec_warnings
    if not (sqlite_ok or zvec_ok) and not rows:
        return {"ok": False, "error": "all_backends_failed", "warnings": warnings}
    return {
        "ok": True,
        "query": query,
        "results": [row.to_dict() for row in rows],
        "warnings": warnings,
    }


def _endpoint_is_live(endpoint: Path) -> bool:
    """True when something already answers the protocol on ``endpoint``."""

    raw = ""
    try:
        if endpoint.is_file():
            raw = endpoint.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not raw:
        return False
    try:
        if raw.isdigit():
            sock = socket.create_connection(("127.0.0.1", int(raw)), timeout=0.5)
        else:
            if not hasattr(socket, "AF_UNIX"):
                return False
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(0.5)
            sock.connect(raw)
    except OSError:
        return False
    try:
        with sock:
            sock.sendall(json.dumps({"op": "ping"}).encode("utf-8") + b"\n")
            buffer = b""
            while b"\n" not in buffer:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buffer += chunk
        return b'"ok"' in buffer
    except OSError:
        return False


def serve(
    backend: EmbeddingBackend,
    endpoint: Path,
    idle_timeout: float,
    max_requests: int,
    use_tcp: bool,
) -> int:
    # Refuse to start when something already answers on this endpoint. Two live
    # daemons with different models is a real failure mode seen here: an old
    # MiniLM daemon (384 dims) stayed up while a new Qwen3 one (1024 dims)
    # started, so clients silently alternated between two vector spaces and
    # indexing looked randomly slow and corrupt. The newcomer exits instead.
    if _endpoint_is_live(endpoint):
        _log(f"already_running endpoint={endpoint} exit")
        return 0

    backend.load()  # fail fast: a daemon that cannot load its model is useless
    # Warm up the optional vector import once so the first search request does
    # not pay its ~150 ms import cost on top of the query.
    try:
        import zvec  # noqa: F401, PLC0415
    except Exception:  # noqa: BLE001 - vector search is optional
        pass

    if endpoint.exists():
        endpoint.unlink()

    # Windows CPython ships without AF_UNIX (observed on 3.14: attribute absent),
    # so probe the capability instead of assuming it. Falling back to TCP
    # loopback keeps one code path rather than failing the whole service.
    if not use_tcp and not hasattr(socket, "AF_UNIX"):
        use_tcp = True
        _log("af_unix_unavailable_falling_back_to_tcp")

    port: int | None = None
    if use_tcp:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        endpoint.write_text(str(port), encoding="utf-8")
    else:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(endpoint))

    server.listen(16)
    server.settimeout(1.0)
    _log(f"listening endpoint={endpoint} transport={'tcp' if use_tcp else 'unix'}")

    stop_requested = threading.Event()
    previous_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_signal(_signum: int, _frame: Any) -> None:
            stop_requested.set()

        for sig in (
            signal.SIGINT,
            getattr(signal, "SIGTERM", None),
            getattr(signal, "SIGBREAK", None),
        ):
            if sig is None:
                continue
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

    served = 0
    last_activity = time.monotonic()
    try:
        while True:
            if stop_requested.is_set():
                _log("signal_exit")
                break
            if idle_timeout and (time.monotonic() - last_activity) > idle_timeout:
                _log("idle_timeout_exit")
                break
            if max_requests and served >= max_requests:
                _log("max_requests_exit")
                break
            try:
                conn, _addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            last_activity = time.monotonic()
            with conn:
                conn.settimeout(120.0)
                try:
                    payload = _recv_line(conn)
                except ValueError:
                    payload = None
                if not payload:
                    continue
                try:
                    request = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    response = {"ok": False, "error": "invalid_json"}
                else:
                    if not isinstance(request, dict):
                        response = {"ok": False, "error": "request_must_be_object"}
                    else:
                        try:
                            response = handle_request(backend, request)
                        except Exception as exc:  # noqa: BLE001 - never kill the daemon
                            detail = re.sub(r"\s+", " ", str(exc)).strip()[:300]
                            response = {"ok": False, "error": f"handler_failed: {detail}"}
                served += 1
                try:
                    conn.sendall(json.dumps(response).encode("utf-8") + b"\n")
                except OSError:
                    pass
                if response.get("shutdown"):
                    _log("shutdown_requested")
                    break
    finally:
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        server.close()
        try:
            if endpoint.exists():
                if not use_tcp or (
                    port is not None and endpoint.read_text(encoding="utf-8").strip() == str(port)
                ):
                    endpoint.unlink()
        except OSError:
            pass
        _log(f"stopped served={served}")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Resident embedding service for Agent Memory.")
    parser.add_argument("--model", default="", help="Model id or absolute local directory.")
    parser.add_argument("--device", default="", help="cuda or cpu.")
    parser.add_argument("--embedding-dim", type=int, default=0)
    parser.add_argument("--endpoint", default="", help="Socket path (or TCP port file).")
    parser.add_argument("--require-local-model", action="store_true")
    parser.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_SECONDS)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--tcp", action="store_true", help="Use TCP loopback instead of AF_UNIX.")
    parser.add_argument("--log-file", default="", help="Optional log file for stdout/stderr (useful under pythonw.exe).")
    parser.add_argument(
        "--from-config",
        action="store_true",
        help=(
            "Read model/device/dim/endpoint from the runtime TOML. Used by the "
            "logon task so a model swap does not require re-registering it, and "
            "so there is exactly one source of truth for these values."
        ),
    )
    return parser.parse_args()


def apply_config_defaults(args: argparse.Namespace) -> argparse.Namespace:
    """Fill unset options from the runtime configuration."""

    if not args.from_config:
        missing = [
            flag
            for flag, value in (
                ("--model", args.model),
                ("--embedding-dim", args.embedding_dim),
                ("--endpoint", args.endpoint),
            )
            if not value
        ]
        if missing:
            raise SystemExit(f"missing required arguments: {', '.join(missing)} (or pass --from-config)")
        return args

    # Imported lazily: --from-config is the only path that needs the config
    # loader, and importing it pulls in TOML parsing we do not otherwise need.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from agent_memory_env import env_value

    if not args.model:
        args.model = env_value("EMBEDDING_MODEL", "")
    if not args.device:
        args.device = env_value("EMBEDDING_DEVICE", "cpu") or "cpu"
    if not args.embedding_dim:
        raw_dim = env_value("EMBEDDING_DIM", "")
        args.embedding_dim = int(raw_dim) if str(raw_dim).strip().isdigit() else 0
    if not args.endpoint:
        args.endpoint = env_value("EMBED_ENDPOINT", "")
    if not args.require_local_model:
        args.require_local_model = str(env_value("REQUIRE_LOCAL_MODEL", "false")).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    missing = [
        name
        for name, value in (
            ("embedding_model", args.model),
            ("embedding_dim", args.embedding_dim),
            ("embed_endpoint", args.endpoint),
        )
        if not value
    ]
    if missing:
        raise SystemExit(f"config missing required keys: {', '.join(missing)}")
    return args


def _configure_logging(log_file: Path | None, endpoint: Path) -> None:
    if log_file is None and sys.stdout is not None and sys.stderr is not None:
        return
    target = log_file if log_file is not None else endpoint.parent / "embed_server.log"
    target.parent.mkdir(parents=True, exist_ok=True)
    stream = target.open("a", encoding="utf-8", errors="replace", buffering=1)
    sys.stdout = stream
    sys.stderr = stream


def main() -> int:
    args = apply_config_defaults(parse_args())
    endpoint = Path(args.endpoint).expanduser()
    endpoint.parent.mkdir(parents=True, exist_ok=True)
    log_file = Path(args.log_file).expanduser() if str(args.log_file).strip() else None
    _configure_logging(log_file, endpoint)
    _log(
        f"starting pid={os.getpid()} model={args.model} device={args.device} "
        f"dim={args.embedding_dim} endpoint={endpoint}"
    )
    backend = EmbeddingBackend(
        args.model, args.device, args.embedding_dim, args.require_local_model
    )
    return serve(backend, endpoint, args.idle_timeout, args.max_requests, args.tcp)


if __name__ == "__main__":
    raise SystemExit(main())
