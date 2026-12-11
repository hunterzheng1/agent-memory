from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_ROOT = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import agent_memory_embed_server as embed_server
import agent_memory_lock as mem_lock
import agent_memory_zvec_index as zvec_index


class _StubBackend:
    def __init__(self, model: str = "qwen3-embedding-0.6b", dim: int = 4) -> None:
        self.model_name = model
        self.device = "cpu"
        self.embedding_dim = dim
        self.require_local = True
        self._model = object()
        self._effective_device = "cpu"

    def load(self) -> None:
        return None

    def embed_query(self, query: str) -> list[float]:
        return [0.5] * self.embedding_dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.25] * self.embedding_dim for _ in texts]


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class EmbedServerClientTests(unittest.TestCase):
    def test_stale_spawn_lock_file_does_not_block_autostart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir(parents=True, exist_ok=True)
            endpoint = run_dir / "embed.sock"
            lock_path = run_dir / "embed.sock.spawn.lock"
            stale_port = _unused_tcp_port()
            endpoint.write_text(str(stale_port), encoding="utf-8")
            lock_path.write_text("", encoding="utf-8")

            backend = _StubBackend(model="C:/models/qwen3-embedding-0.6b", dim=4)
            live_endpoint = run_dir / "live.sock"
            server_thread = threading.Thread(
                target=embed_server.serve,
                args=(backend, live_endpoint, 30.0, 0, True),
                daemon=True,
            )
            server_thread.start()
            try:
                deadline = time.monotonic() + 5.0
                while not live_endpoint.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(live_endpoint.exists())
                live_port = live_endpoint.read_text(encoding="utf-8").strip()

                endpoint_cleared_before_popen = False

                def fake_popen(*_args: object, **_kwargs: object) -> mock.MagicMock:
                    nonlocal endpoint_cleared_before_popen
                    endpoint_cleared_before_popen = not endpoint.exists()
                    endpoint.write_text(live_port, encoding="utf-8")
                    proc = mock.MagicMock()
                    proc.poll.return_value = None
                    return proc

                client = zvec_index.EmbedServerClient(
                    endpoint=endpoint,
                    expected_model="C:/models/qwen3-embedding-0.6b",
                    expected_dim=4,
                    ping_timeout=0.2,
                    startup_timeout=5.0,
                    autostart=True,
                )
                started = time.monotonic()
                with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
                    ok = client.probe()
                elapsed = time.monotonic() - started

                self.assertTrue(ok)
                self.assertTrue(endpoint_cleared_before_popen)
                self.assertLess(elapsed, 2.0)
                client._request({"op": "shutdown"}, timeout=1.0)
            finally:
                server_thread.join(timeout=3.0)

    def test_crashed_spawn_fails_fast_without_waiting_startup_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            endpoint = Path(tmp) / "run" / "embed.sock"
            crashed_proc = mock.MagicMock()
            crashed_proc.poll.return_value = 1

            client = zvec_index.EmbedServerClient(
                endpoint=endpoint,
                expected_model="qwen3-embedding-0.6b",
                expected_dim=4,
                ping_timeout=0.1,
                startup_timeout=30.0,
                autostart=True,
            )
            started = time.monotonic()
            with mock.patch.object(subprocess, "Popen", return_value=crashed_proc):
                ok = client.probe()
            elapsed = time.monotonic() - started

            self.assertFalse(ok)
            self.assertTrue(client._disabled)
            self.assertLess(elapsed, 2.0)

    def test_autostart_disabled_does_not_loop_in_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            endpoint = Path(tmp) / "run" / "embed.sock"
            client = zvec_index.EmbedServerClient(
                endpoint=endpoint,
                expected_model="qwen3-embedding-0.6b",
                expected_dim=4,
                ping_timeout=0.1,
                startup_timeout=30.0,
                autostart=False,
            )
            started = time.monotonic()
            with mock.patch.object(client, "_request", wraps=client._request) as req_mock:
                ok = client.probe()
            elapsed = time.monotonic() - started

            self.assertFalse(ok)
            self.assertTrue(client._disabled)
            self.assertEqual(req_mock.call_count, 1)
            self.assertLess(elapsed, 1.0)

    def test_concurrent_spawn_lock_holder_respects_deadline_and_exits_when_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir(parents=True, exist_ok=True)
            endpoint = run_dir / "embed.sock"
            lock_path = run_dir / "embed.sock.spawn.lock"

            lock_handle = lock_path.open("a+", encoding="utf-8")
            self.assertTrue(mem_lock.try_lock(lock_handle, exclusive=True))

            def release_later() -> None:
                time.sleep(0.2)
                try:
                    mem_lock.unlock(lock_handle)
                finally:
                    lock_handle.close()

            releaser = threading.Thread(target=release_later, daemon=True)
            releaser.start()
            try:
                client = zvec_index.EmbedServerClient(
                    endpoint=endpoint,
                    expected_model="qwen3-embedding-0.6b",
                    expected_dim=4,
                    ping_timeout=0.1,
                    startup_timeout=30.0,
                    autostart=True,
                )
                started = time.monotonic()
                ok = client.probe()
                elapsed = time.monotonic() - started
            finally:
                releaser.join(timeout=2.0)
                if not lock_handle.closed:
                    try:
                        mem_lock.unlock(lock_handle)
                    except OSError:
                        pass
                    lock_handle.close()

            self.assertFalse(ok)
            self.assertTrue(client._disabled)
            self.assertLess(elapsed, 2.0)

    def test_embed_documents_uses_doc_timeout_and_disables_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            endpoint = Path(tmp) / "run" / "embed.sock"
            client = zvec_index.EmbedServerClient(
                endpoint=endpoint,
                expected_model="qwen3-embedding-0.6b",
                expected_dim=4,
                timeout=2.0,
                ping_timeout=0.4,
                doc_timeout=25.0,
                autostart=False,
            )
            calls: list[tuple[dict[str, object], float | None]] = []

            def fake_request(payload: dict[str, object], timeout: float | None = None) -> dict[str, object] | None:
                calls.append((payload, timeout))
                op = payload.get("op")
                if op == "ping":
                    return {"ok": True, "dim": 4, "model": "qwen3-embedding-0.6b"}
                return None

            with mock.patch.object(client, "_request", side_effect=fake_request):
                self.assertTrue(client.probe())
                self.assertIsNone(client.embed_documents(["hello"]))
                # Subsequent call should short-circuit because client disabled itself.
                self.assertIsNone(client.embed_query("hello"))

            self.assertEqual(calls[0][1], 0.4)
            self.assertEqual(calls[1][1], 25.0)
            self.assertEqual(len(calls), 2)
            self.assertTrue(client._disabled)
            self.assertFalse(client._verified)

    def test_serve_tcp_roundtrip_and_cleans_up_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            endpoint = Path(tmp) / "run" / "embed.sock"
            endpoint.parent.mkdir(parents=True, exist_ok=True)
            backend = _StubBackend(model="C:/models/qwen3-embedding-0.6b", dim=4)
            thread = threading.Thread(
                target=embed_server.serve,
                args=(backend, endpoint, 30.0, 0, True),
                daemon=True,
            )
            thread.start()
            try:
                deadline = time.monotonic() + 5.0
                while not endpoint.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(endpoint.exists())

                client = zvec_index.EmbedServerClient(
                    endpoint=endpoint,
                    expected_model="C:/models/qwen3-embedding-0.6b",
                    expected_dim=4,
                    autostart=False,
                )
                self.assertTrue(client.probe())
                self.assertEqual(client.embed_query("test"), [0.5, 0.5, 0.5, 0.5])
                self.assertEqual(
                    client.embed_documents(["a", "b"]),
                    [[0.25, 0.25, 0.25, 0.25], [0.25, 0.25, 0.25, 0.25]],
                )
                reply = client._request({"op": "shutdown"}, timeout=2.0)
                self.assertEqual(reply, {"ok": True, "shutdown": True})
            finally:
                thread.join(timeout=5.0)

            self.assertFalse(thread.is_alive())
            self.assertFalse(endpoint.exists())


if __name__ == "__main__":
    unittest.main()
