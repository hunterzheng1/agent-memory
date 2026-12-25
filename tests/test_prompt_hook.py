from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = REPO_ROOT / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))


def load_prompt_hook():
    path = REPO_ROOT / "scripts" / "agent_memory_prompt_hook.py"
    spec = importlib.util.spec_from_file_location("test_prompt_hook_module", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PromptHookAntigravityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_prompt_hook()

    def test_session_start_emits_inject_steps(self) -> None:
        stdout = io.StringIO()
        payload = {"conversationId": "conv-123"}
        with (
            mock.patch.object(sys, "argv", ["agent_memory_prompt_hook.py", "--actor", "antigravity", "--event", "session-start"]),
            mock.patch.object(self.module, "read_payload", return_value=payload),
            mock.patch.object(self.module, "heartbeat"),
            contextlib.redirect_stdout(stdout),
        ):
            rc = self.module.main()

        self.assertEqual(rc, 0)
        out = json.loads(stdout.getvalue())
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("antigravity", msg)
        self.assertIn("conv-123", msg)

    def test_pre_invocation_dedupes_same_prompt_across_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            payload = {"conversationId": "conv-456", "lastUserInput": "查询 agent-memory 项目状态"}
            fake_results = [
                {
                    "title": "Agent Memory",
                    "memory_type": "project",
                    "verified_at": "2026-11-30",
                    "path": "/vault/项目/agent-memory.md",
                    "score": 5.0,
                    "hit": "项目状态正常",
                }
            ]

            with (
                mock.patch.object(self.module, "_state_dir", return_value=state_dir),
                mock.patch.object(self.module, "heartbeat"),
                mock.patch.object(self.module, "read_payload", return_value=payload),
                mock.patch.object(self.module, "search", return_value=fake_results) as mock_search,
                mock.patch.object(sys, "argv", ["agent_memory_prompt_hook.py", "--actor", "antigravity"]),
            ):
                stdout1 = io.StringIO()
                with contextlib.redirect_stdout(stdout1):
                    rc1 = self.module.main()
                self.assertEqual(rc1, 0)
                out1 = json.loads(stdout1.getvalue())
                self.assertIn("Agent Memory", out1["injectSteps"][0]["systemMessage"]["systemMessage"])
                self.assertEqual(mock_search.call_count, 1)

                stdout2 = io.StringIO()
                with contextlib.redirect_stdout(stdout2):
                    rc2 = self.module.main()
                self.assertEqual(rc2, 0)
                self.assertEqual(stdout2.getvalue(), "")
                self.assertEqual(mock_search.call_count, 1)


class PromptHookKiroTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_prompt_hook()

    def _run(self, argv: list[str], payload: dict[str, object]) -> tuple[int, str]:
        stdout = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["agent_memory_prompt_hook.py", *argv]),
            mock.patch.object(self.module, "read_payload", return_value=payload),
            mock.patch.object(self.module, "heartbeat"),
            mock.patch.object(self.module, "_state_dir", return_value=None),
            contextlib.redirect_stdout(stdout),
        ):
            rc = self.module.main()
        return rc, stdout.getvalue()

    def test_session_start_prints_plain_text_with_session_id(self) -> None:
        rc, out = self._run(
            ["--actor", "kiro", "--event", "session-start"],
            {"hook_event_name": "SessionStart", "session_id": "sess_abc"},
        )

        self.assertEqual(rc, 0)
        # Kiro injects stdout verbatim: JSON here would reach the model as braces.
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn("kiro", out)
        self.assertIn("sess_abc", out)

    def test_recall_prints_plain_text_not_json(self) -> None:
        entries = [
            {
                "title": "Agent Memory",
                "memory_type": "project",
                "verified_at": "2026-12-01",
                "path": "/vault/项目/agent-memory.md",
                "score": 5.0,
                "hit": "项目状态正常",
            }
        ]
        with mock.patch.object(self.module, "search", return_value=entries) as search:
            rc, out = self._run(
                ["--actor", "kiro"],
                {"session_id": "sess_abc", "prompt": "查询 agent-memory 项目状态"},
            )

        self.assertEqual(rc, 0)
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn("Agent Memory", out)
        self.assertEqual(search.call_args.args[1].actor, "kiro")

    def test_recall_falls_back_to_user_prompt_env(self) -> None:
        with (
            mock.patch.dict("os.environ", {"USER_PROMPT": "查询 agent-memory 项目状态"}),
            mock.patch.object(self.module, "search", return_value=[]) as search,
        ):
            rc, out = self._run(["--actor", "kiro"], {"session_id": "sess_abc"})

        self.assertEqual((rc, out), (0, ""))
        self.assertEqual(search.call_args.args[0], "查询 agent-memory 项目状态")

    def test_short_prompt_is_skipped(self) -> None:
        with mock.patch.object(self.module, "search") as search:
            rc, out = self._run(["--actor", "kiro"], {"session_id": "sess_abc", "prompt": "继续"})

        self.assertEqual((rc, out), (0, ""))
        search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
