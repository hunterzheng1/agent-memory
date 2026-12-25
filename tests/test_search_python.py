from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock


SCRIPTS_ROOT = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import agent_memory_search as search


def _search_args(**overrides: object) -> Namespace:
    values: dict[str, object] = {
        "query": "semantic query",
        "limit": 5,
        "no_zvec": False,
        "force_rg": False,
        "no_log": True,
        "zvec_timeout": 5,
        "zvec_max_distance": 0.72,
        "rg_timeout": 15,
        "track": "",
        "memory_type": "",
        "project_id": "",
        "current_project": "",
        "cross_project": False,
        "as_of": "",
        "user_id": "",
        "agent_id": "",
        "agent_scope": "",
        "app_id": "",
        "session_id": "",
        "status": "",
        "has_open_loop": False,
        "include_inactive": False,
        "include_supporting": False,
    }
    values.update(overrides)
    return Namespace(**values)


def _serve_once(response: dict[str, object]) -> tuple[Path, list[dict[str, object]], threading.Thread]:
    import tempfile

    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    endpoint = Path(tmp.name) / "embed.sock"
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    endpoint.write_text(str(port), encoding="utf-8")
    received: list[dict[str, object]] = []

    def run() -> None:
        try:
            conn, _ = server.accept()
            with conn:
                buffer = bytearray()
                while b"\n" not in buffer:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buffer.extend(chunk)
                line = bytes(buffer).split(b"\n", 1)[0]
                if line:
                    received.append(json.loads(line.decode("utf-8")))
                conn.sendall(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
        finally:
            server.close()
            tmp.cleanup()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return endpoint, received, thread


class SearchPythonTests(unittest.TestCase):
    def test_zvec_search_uses_configured_python(self) -> None:
        args = Namespace(
            no_zvec=False,
            query="semantic query",
            limit=3,
            zvec_timeout=5,
            zvec_max_distance=0.8,
        )
        completed = subprocess.CompletedProcess([], 0, stdout='{"results": []}', stderr="")
        with mock.patch.object(search, "ZVEC_PYTHON", "/custom/vector/python"):
            with mock.patch.object(search.subprocess, "run", return_value=completed) as run:
                results, warnings = search.zvec_search(args)

        self.assertEqual(results, [])
        self.assertEqual(warnings, [])
        self.assertEqual(run.call_args.args[0][0], "/custom/vector/python")
        self.assertEqual(run.call_args.args[0][1], str(search.ZVEC_SCRIPT))

    def test_run_search_uses_embed_server_fast_path_and_restores_results(self) -> None:
        payload = {
            "ok": True,
            "query": "semantic query",
            "warnings": ["server warning"],
            "results": [
                {
                    "path": "C:/vault/工作流/a.md",
                    "rel_path": "工作流/a.md",
                    "title": "A",
                    "memory_type": "workflow",
                    "track": "workflow",
                    "project_id": "project-a",
                    "status": "active",
                    "verified_at": "2026-07-01",
                    "verified_at_source": "frontmatter",
                    "valid_until": "2026-08-01",
                    "time_status": "current",
                    "scope_status": "current_project",
                    "policy_warnings": ["memory_expires_today"],
                    "can_authorize_action": False,
                    "requires_live_verification": True,
                    "analogy_only": False,
                    "current_project_context": "project-a",
                    "user_id": "u1",
                    "agent_id": "a1",
                    "agent_scope": "shared",
                    "app_id": "app",
                    "session_id": "s1",
                    "summary": "summary text",
                    "hit": "hit text",
                    "sources": ["sqlite", "zvec"],
                    "score": 3.1416,
                    "source_details": {"sqlite_rank": 1, "zvec_rank": 1, "zvec_raw_distance": 0.25},
                }
            ],
        }
        endpoint, received, thread = _serve_once(payload)
        args = _search_args()
        with (
            mock.patch.object(search, "EMBED_SERVER_ENABLED", True),
            mock.patch.object(search, "EMBED_ENDPOINT", endpoint),
            mock.patch.object(search, "STATE_DB", Path("C:/vault/state.sqlite")),
            mock.patch.object(search, "DEFAULT_COLLECTION_PATH", Path("C:/vault/zvec")),
            mock.patch.object(search, "sqlite_search") as sqlite_mock,
            mock.patch.object(search, "zvec_search") as zvec_mock,
            mock.patch.object(search.subprocess, "run") as run_mock,
        ):
            rows, warnings, all_failed = search.run_search(args)
        thread.join(timeout=3.0)

        self.assertFalse(all_failed)
        self.assertEqual(warnings, ["server warning"])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.sources, {"sqlite", "zvec"})
        self.assertEqual(row.source_details["zvec_rank"], 1)
        self.assertEqual(row.policy_warnings, ["memory_expires_today"])
        self.assertEqual(row.time_status, "current")
        self.assertEqual(row.scope_status, "current_project")
        self.assertEqual(row.score, 3.1416)
        self.assertEqual(row.hit, "hit text")
        self.assertEqual(row.to_dict()["sources"], ["sqlite", "zvec"])
        self.assertEqual(sqlite_mock.call_count, 0)
        self.assertEqual(zvec_mock.call_count, 0)
        self.assertEqual(run_mock.call_count, 0)

        self.assertEqual(len(received), 1)
        request = received[0]
        self.assertEqual(request["op"], "search")
        self.assertEqual(request["query"], "semantic query")
        self.assertTrue(request["no_log"])
        self.assertEqual(request["expected_state_db"], str(Path("C:/vault/state.sqlite").resolve()))
        self.assertEqual(request["expected_collection_path"], str(Path("C:/vault/zvec").resolve()))

    def test_run_search_falls_back_when_embed_server_errors(self) -> None:
        sentinel = search.SearchResult(
            path="/vault/a.md", rel_path="a.md", status="active", sources={"sqlite"}
        )
        for label, response in (
            ("unknown_op", {"ok": False, "error": "unknown_op"}),
            ("scope_mismatch", {"ok": False, "error": "scope_mismatch"}),
        ):
            with self.subTest(label=label):
                endpoint, _received, thread = _serve_once(response)
                args = _search_args()
                with (
                    mock.patch.object(search, "EMBED_SERVER_ENABLED", True),
                    mock.patch.object(search, "EMBED_ENDPOINT", endpoint),
                    mock.patch.object(search, "sqlite_search", return_value=([sentinel], [])) as sqlite_mock,
                    mock.patch.object(search, "zvec_search", return_value=([], [])) as zvec_mock,
                ):
                    rows, warnings, all_failed = search.run_search(args)
                thread.join(timeout=3.0)
                self.assertFalse(all_failed)
                self.assertEqual(warnings, [])
                self.assertEqual(rows, [sentinel])
                self.assertEqual(sqlite_mock.call_count, 1)
                self.assertEqual(zvec_mock.call_count, 1)

    def test_run_search_falls_back_when_embed_server_refuses_connection(self) -> None:
        import tempfile

        sentinel = search.SearchResult(
            path="/vault/a.md", rel_path="a.md", status="active", sources={"sqlite"}
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw_tmp:
            endpoint = Path(raw_tmp) / "embed.sock"
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
            probe.close()
            endpoint.write_text(str(port), encoding="utf-8")
            args = _search_args()
            with (
                mock.patch.object(search, "EMBED_SERVER_ENABLED", True),
                mock.patch.object(search, "EMBED_ENDPOINT", endpoint),
                mock.patch.object(search, "sqlite_search", return_value=([sentinel], [])) as sqlite_mock,
                mock.patch.object(search, "zvec_search", return_value=([], [])) as zvec_mock,
            ):
                rows, warnings, all_failed = search.run_search(args)
        self.assertFalse(all_failed)
        self.assertEqual(warnings, [])
        self.assertEqual(rows, [sentinel])
        self.assertEqual(sqlite_mock.call_count, 1)
        self.assertEqual(zvec_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
