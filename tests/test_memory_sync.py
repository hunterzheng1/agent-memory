from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.subprocess_env import isolated_subprocess_env


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
TEMPLATE = REPO_ROOT / "templates" / "vault"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def git(root: Path, *args: str, check: bool = True) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if check and completed.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {completed.stderr}{completed.stdout}"
        )
    return completed.stdout.strip()


def run(command: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 120):
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        input="",
        check=False,
    )


def load_module(name: str, filename: str):
    path = SCRIPTS / filename
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class SyncFixture:
    """Two local clones sharing one bare remote; completely offline."""

    def __init__(self, tmp: Path, *, remote_name: str = "origin") -> None:
        self.tmp = tmp
        self.remote = tmp / "remote.git"
        self.local = tmp / "local"
        self.peer = tmp / "peer"
        self.remote_name = remote_name
        git(tmp, "init", "--bare", "-q", str(self.remote))
        self.local.mkdir()
        git(self.local, "init", "-q")
        git(self.local, "config", "user.name", "Agent Memory Test")
        git(self.local, "config", "user.email", "test@example.invalid")
        shutil.copytree(TEMPLATE, self.local / "AgentMemory")
        git(self.local, "add", "AgentMemory")
        git(self.local, "commit", "-qm", "baseline")
        branch = git(self.local, "rev-parse", "--abbrev-ref", "HEAD")
        self.branch = branch
        git(self.local, "remote", "add", remote_name, str(self.remote))
        git(self.local, "push", "-q", "-u", remote_name, branch)
        git(tmp, "clone", "-q", str(self.remote), str(self.peer))
        git(self.peer, "config", "user.name", "Peer Test")
        git(self.peer, "config", "user.email", "peer@example.invalid")
        self.vault = self.local / "AgentMemory"
        self.peer_vault = self.peer / "AgentMemory"
        self.note_rel = Path("AgentMemory") / "项目" / "_模板-项目.md"
        self.note = self.local / self.note_rel
        self.peer_note = self.peer / self.note_rel

    def make_runtime(self, root: Path, *, auto_push: bool = False, auto_pull: bool = False,
                     branch: str = "", min_interval: int = 60) -> dict[str, object]:
        root.mkdir(parents=True, exist_ok=True)
        config_dir = root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        state_db = root / "state.sqlite"
        config_path = config_dir / "agent-memory.toml"
        lines = [
            f'memory_root = "{(self.vault if root.name != "peer-runtime" else self.peer_vault).as_posix()}"',
            f'git_root = "{(self.local if root.name != "peer-runtime" else self.peer).as_posix()}"',
            f'config_root = "{root.as_posix()}"',
            f'state_db = "{state_db.as_posix()}"',
            f'closeout_log = "{(root / "logs" / "closeout.jsonl").as_posix()}"',
            f'audit_run_log = "{(root / "logs" / "audit_runs.jsonl").as_posix()}"',
            f'python = "{Path(sys.executable).as_posix()}"',
            "",
            "[semantic_retrieval]",
            "enabled = false",
            f'python = "{Path(sys.executable).as_posix()}"',
            "",
            "[closeout]",
            f"auto_push = {'true' if auto_push else 'false'}",
            "",
            "[sync]",
            f"auto_pull = {'true' if auto_pull else 'false'}",
            f'remote = "{self.remote_name}"',
            f'branch = "{branch}"',
            f"pull_min_interval_seconds = {min_interval}",
            "timeout_seconds = 10",
        ]
        config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        repo = self.peer if root.name == "peer-runtime" else self.local
        vault = self.peer_vault if root.name == "peer-runtime" else self.vault
        env = isolated_subprocess_env(
            {
                "AGENT_MEMORY_CONFIG_FILE": str(config_path),
                "AGENT_MEMORY_ROOT": str(vault),
                "AGENT_MEMORY_GIT_ROOT": str(repo),
            }
        )
        for script, extra in (
            ("agent_memory_evolution.py", ["--init", "--scan"]),
            ("agent_memory_index.py", ["--init", "--scan"]),
        ):
            completed = run(
                [sys.executable, str(SCRIPTS / script), *extra],
                cwd=REPO_ROOT,
                env=env,
            )
            if completed.returncode != 0:
                raise AssertionError(completed.stderr + completed.stdout)
        return {
            "root": root,
            "state_db": state_db,
            "config_path": config_path,
            "closeout_log": root / "logs" / "closeout.jsonl",
            "env": env,
            "repo": repo,
            "vault": vault,
        }


class MemorySyncBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name).resolve()
        self.fixture = SyncFixture(self.tmp)
        self.runtime = self.fixture.make_runtime(self.tmp / "runtime")
        self.peer_runtime = self.fixture.make_runtime(self.tmp / "peer-runtime")

    def tearDown(self) -> None:
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def closeout(self, *extra: str, runtime: dict[str, object] | None = None):
        runtime = runtime or self.runtime
        command = [
            sys.executable,
            str(SCRIPTS / "agent_memory_closeout.py"),
            "--actor",
            "codex",
            "--session-id",
            "sync-session",
            "--commit",
            "--skip-zvec",
            "--no-zvec",
            "--skip-audit",
            "--trigger",
            "test",
            "--lock-timeout",
            "30",
            "--json",
            *extra,
        ]
        return run(command, cwd=REPO_ROOT, env=runtime["env"])

    def touch_local_note(self, text: str) -> None:
        self.fixture.note.write_text(
            self.fixture.note.read_text(encoding="utf-8") + f"\n{text}\n",
            encoding="utf-8",
        )

    def peer_commit_new_file(self, name: str = "peer-note.md") -> str:
        target = self.fixture.peer_vault / "项目" / name
        target.write_text(f"# Peer note\n\n{name}\n", encoding="utf-8")
        git(self.fixture.peer, "add", str(Path("AgentMemory") / "项目" / name))
        git(self.fixture.peer, "commit", "-qm", "peer commit")
        git(self.fixture.peer, "push", "-q", "origin", self.fixture.branch)
        return git(self.fixture.peer, "rev-parse", "HEAD")


class CloseoutPushTests(MemorySyncBase):
    def test_default_auto_push_false_does_not_push(self) -> None:
        self.touch_local_note("Default no push change.")
        before_remote = git(self.fixture.remote, "rev-parse", self.fixture.branch)
        completed = self.closeout()
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["steps"]["push"]["skipped"])
        self.assertEqual(payload["steps"]["push"]["detail"], "auto_push_disabled")
        self.assertEqual(git(self.fixture.remote, "rev-parse", self.fixture.branch), before_remote)
        self.assertNotEqual(git(self.fixture.local, "rev-parse", "HEAD"), before_remote)

    def test_auto_push_true_pushes_closeout_commit(self) -> None:
        runtime = self.fixture.make_runtime(self.tmp / "runtime-push", auto_push=True)
        self.touch_local_note("Auto push change.")
        completed = self.closeout(runtime=runtime)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["steps"]["push"]["skipped"], payload["steps"]["push"])
        self.assertTrue(payload["steps"]["push"]["ok"], payload["steps"]["push"])
        self.assertEqual(
            git(self.fixture.remote, "rev-parse", self.fixture.branch),
            git(self.fixture.local, "rev-parse", "HEAD"),
        )

    def test_explicit_push_flag_pushes_without_config(self) -> None:
        self.touch_local_note("Explicit push change.")
        completed = self.closeout("--push")
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["steps"]["push"]["ok"], payload["steps"]["push"])
        self.assertEqual(
            git(self.fixture.remote, "rev-parse", self.fixture.branch),
            git(self.fixture.local, "rev-parse", "HEAD"),
        )

    def test_no_push_overrides_auto_push(self) -> None:
        runtime = self.fixture.make_runtime(self.tmp / "runtime-nopush", auto_push=True)
        before_remote = git(self.fixture.remote, "rev-parse", self.fixture.branch)
        self.touch_local_note("No push override change.")
        completed = self.closeout("--no-push", runtime=runtime)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["steps"]["push"]["skipped"])
        self.assertEqual(payload["steps"]["push"]["detail"], "no_push")
        self.assertEqual(git(self.fixture.remote, "rev-parse", self.fixture.branch), before_remote)

    def test_push_failure_keeps_closeout_ok_and_local_commit(self) -> None:
        runtime = self.fixture.make_runtime(self.tmp / "runtime-offline", auto_push=True)
        # Point origin at a missing repository: local closeout must still succeed.
        git(self.fixture.local, "remote", "set-url", "origin", str(self.tmp / "missing.git"))
        self.touch_local_note("Offline push change.")
        completed = self.closeout(runtime=runtime)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["steps"]["push"]["ok"])
        self.assertFalse(payload["steps"]["push"]["skipped"])
        self.assertTrue(any("push failed" in item for item in payload["info"]), payload["info"])
        commit = payload["commit"]
        self.assertTrue(commit and commit != "skipped")
        self.assertEqual(git(self.fixture.local, "rev-parse", "HEAD"), commit)

    def test_non_fast_forward_push_rebases_and_observations_stay_clean(self) -> None:
        runtime = self.fixture.make_runtime(self.tmp / "runtime-rebase", auto_push=True)
        peer_head = self.peer_commit_new_file()
        self.touch_local_note("Local rebase change.")
        completed = self.closeout(runtime=runtime)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok")
        push_step = payload["steps"]["push"]
        self.assertTrue(push_step["ok"], push_step)
        self.assertEqual(
            git(self.fixture.remote, "rev-parse", self.fixture.branch),
            git(self.fixture.local, "rev-parse", "HEAD"),
        )
        new_head = git(self.fixture.local, "rev-parse", "HEAD")
        self.assertNotEqual(new_head, peer_head)
        self.assertEqual(payload["git_head_after"], new_head)
        self.assertEqual(payload["git_observed_through"], new_head)

        with sqlite3.connect(runtime["state_db"]) as conn:
            rows = {
                str(row[0]): (str(row[1]), str(row[2]))
                for row in conn.execute(
                    "SELECT path, git_commit, git_blob_oid FROM memory_file_observations"
                )
            }
        local_obs = rows.get(str(self.fixture.note.resolve()))
        self.assertIsNotNone(local_obs, rows.keys())
        self.assertEqual(local_obs[0], new_head)
        peer_note = (self.fixture.vault / "项目" / "peer-note.md").resolve()
        peer_obs = rows.get(str(peer_note))
        self.assertIsNotNone(peer_obs, rows.keys())
        self.assertEqual(peer_obs[0], new_head)

        stop_hook = load_module("test_memory_sync_stop_hook", "agent_memory_stop_hook.py")
        stop_hook.GIT_ROOT = self.fixture.local
        stop_hook.VAULT_ROOT = self.fixture.vault
        stop_hook.STATE_DB = runtime["state_db"]
        stop_hook.LOG_PATH = runtime["closeout_log"]
        self.assertEqual(stop_hook.pending_paths(), [])


class PullVaultTests(MemorySyncBase):
    def load_sync(self):
        return load_module("test_memory_sync_module", "agent_memory_sync.py")

    def test_pull_fetches_peer_commit_refreshes_index_and_observes(self) -> None:
        sync = self.load_sync()
        peer_head = self.peer_commit_new_file("pulled.md")
        result = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            self.runtime["root"],
            remote="origin",
            branch=self.fixture.branch,
            timeout=10,
            force=True,
            state_db=self.runtime["state_db"],
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["updated"], result)
        self.assertEqual(result["head_after"], peer_head)
        self.assertEqual(len(result["pulled_files"]), 1)
        self.assertEqual(result["observed_count"], 1)
        self.assertTrue(result["index_ok"])
        self.assertEqual(git(self.fixture.local, "rev-parse", "HEAD"), peer_head)

        stop_hook = load_module("test_memory_sync_stop_hook_pull", "agent_memory_stop_hook.py")
        stop_hook.GIT_ROOT = self.fixture.local
        stop_hook.VAULT_ROOT = self.fixture.vault
        stop_hook.STATE_DB = self.runtime["state_db"]
        stop_hook.LOG_PATH = self.runtime["closeout_log"]
        self.assertEqual(stop_hook.pending_paths(), [])

        log_path = self.runtime["root"] / "logs" / "sync.jsonl"
        self.assertTrue(log_path.is_file())
        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]
        self.assertTrue(any(entry.get("action") == "pull" and entry.get("ok") for entry in entries))

    def test_pull_conflict_aborts_rebase_and_keeps_worktree_clean(self) -> None:
        sync = self.load_sync()
        self.touch_local_note("Local conflicting edit.")
        git(self.fixture.local, "add", str(self.fixture.note_rel))
        git(self.fixture.local, "commit", "-qm", "local conflict")
        self.fixture.peer_note.write_text("# Conflicting peer edit\n", encoding="utf-8")
        git(self.fixture.peer, "add", str(self.fixture.note_rel))
        git(self.fixture.peer, "commit", "-qm", "peer conflict")
        git(self.fixture.peer, "push", "-q", "origin", self.fixture.branch)

        result = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            self.runtime["root"],
            remote="origin",
            branch=self.fixture.branch,
            timeout=10,
            force=True,
            state_db=self.runtime["state_db"],
        )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["detail"], "pull_failed")
        self.assertEqual(git(self.fixture.local, "status", "--porcelain"), "")
        git_dir = Path(git(self.fixture.local, "rev-parse", "--git-dir"))
        if not git_dir.is_absolute():
            git_dir = self.fixture.local / git_dir
        self.assertFalse((git_dir / "rebase-merge").exists())
        self.assertFalse((git_dir / "rebase-apply").exists())

    def test_pull_throttle_and_force(self) -> None:
        sync = self.load_sync()
        self.peer_commit_new_file("throttle-1.md")
        first = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            self.runtime["root"],
            remote="origin",
            branch=self.fixture.branch,
            timeout=10,
            min_interval_seconds=3600,
            refresh_index=False,
            state_db=self.runtime["state_db"],
        )
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["updated"], first)

        self.peer_commit_new_file("throttle-2.md")
        second = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            self.runtime["root"],
            remote="origin",
            branch=self.fixture.branch,
            timeout=10,
            min_interval_seconds=3600,
            refresh_index=False,
            state_db=self.runtime["state_db"],
        )
        self.assertTrue(second["ok"])
        self.assertTrue(second["skipped"])
        self.assertEqual(second["detail"], "throttled")

        forced = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            self.runtime["root"],
            remote="origin",
            branch=self.fixture.branch,
            timeout=10,
            min_interval_seconds=3600,
            force=True,
            refresh_index=False,
            state_db=self.runtime["state_db"],
        )
        self.assertTrue(forced["ok"], forced)
        self.assertTrue(forced["updated"], forced)

    def test_pull_without_remote_is_skipped(self) -> None:
        sync = self.load_sync()
        git(self.fixture.local, "remote", "remove", "origin")
        result = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            self.runtime["root"],
            force=True,
            refresh_index=False,
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["detail"], "no_remote")


class SessionStartAutoPullTests(MemorySyncBase):
    def test_prompt_hook_session_start_pulls_and_reports_update(self) -> None:
        runtime = self.fixture.make_runtime(
            self.tmp / "runtime-prompt", auto_pull=True, min_interval=0
        )
        self.peer_commit_new_file("prompt-pull.md")
        env = dict(runtime["env"])
        env["AGENT_MEMORY_CONFIG_FILE"] = str(runtime["config_path"])
        completed = run(
            [
                sys.executable,
                str(SCRIPTS / "agent_memory_prompt_hook.py"),
                "--actor",
                "claude",
                "--event",
                "session-start",
            ],
            cwd=REPO_ROOT,
            env=env,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("已同步远端记忆更新", completed.stdout)
        self.assertEqual(
            git(self.fixture.local, "rev-parse", "HEAD"),
            git(self.fixture.peer, "rev-parse", "HEAD"),
        )

    def test_prompt_hook_session_start_fails_open_when_remote_unreachable(self) -> None:
        runtime = self.fixture.make_runtime(
            self.tmp / "runtime-prompt-fail", auto_pull=True, min_interval=0
        )
        git(self.fixture.local, "remote", "set-url", "origin", str(self.tmp / "missing.git"))
        env = dict(runtime["env"])
        completed = run(
            [
                sys.executable,
                str(SCRIPTS / "agent_memory_prompt_hook.py"),
                "--actor",
                "claude",
                "--event",
                "session-start",
            ],
            cwd=REPO_ROOT,
            env=env,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Agent Memory Vault 已接入", completed.stdout)

    def test_prompt_event_never_triggers_pull(self) -> None:
        runtime = self.fixture.make_runtime(
            self.tmp / "runtime-prompt-event", auto_pull=True, min_interval=0
        )
        stamp = runtime["root"] / "hooks" / "sync-pull-stamp.json"
        env = dict(runtime["env"])
        completed = run(
            [
                sys.executable,
                str(SCRIPTS / "agent_memory_prompt_hook.py"),
                "--actor",
                "claude",
                "--event",
                "prompt",
            ],
            cwd=REPO_ROOT,
            env=env,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(stamp.exists())


class MemoryctlSyncTests(MemorySyncBase):
    def test_memoryctl_sync_status_pull_push(self) -> None:
        peer_head = self.peer_commit_new_file("ctl-pull.md")
        status = run(
            [sys.executable, str(SCRIPTS / "memoryctl"), "--actor", "codex", "sync", "status", "--json"],
            cwd=REPO_ROOT,
            env=self.runtime["env"],
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        status_payload = json.loads(status.stdout)
        self.assertTrue(status_payload["ok"])
        self.assertEqual(status_payload["remote"], "origin")

        pull = run(
            [
                sys.executable,
                str(SCRIPTS / "memoryctl"),
                "--actor",
                "codex",
                "sync",
                "pull",
                "--force",
                "--no-index",
                "--json",
            ],
            cwd=REPO_ROOT,
            env=self.runtime["env"],
        )
        self.assertEqual(pull.returncode, 0, pull.stderr)
        pull_payload = json.loads(pull.stdout)
        self.assertTrue(pull_payload["ok"], pull_payload)
        self.assertTrue(pull_payload["updated"], pull_payload)
        self.assertEqual(git(self.fixture.local, "rev-parse", "HEAD"), peer_head)

        self.touch_local_note("Memoryctl push change.")
        git(self.fixture.local, "add", str(self.fixture.note_rel))
        git(self.fixture.local, "commit", "-qm", "memoryctl local commit")
        local_head = git(self.fixture.local, "rev-parse", "HEAD")
        push = run(
            [
                sys.executable,
                str(SCRIPTS / "memoryctl"),
                "--actor",
                "codex",
                "sync",
                "push",
                "--json",
            ],
            cwd=REPO_ROOT,
            env=self.runtime["env"],
        )
        self.assertEqual(push.returncode, 0, push.stderr)
        push_payload = json.loads(push.stdout)
        self.assertTrue(push_payload["ok"], push_payload)
        self.assertEqual(
            git(self.fixture.remote, "rev-parse", self.fixture.branch), local_head
        )


class PushAfterRebaseTests(MemorySyncBase):
    """Covers the push_vault rebase branch that the closeout tests above do not hit."""

    def load_sync(self):
        return load_module("test_memory_sync_module_push", "agent_memory_sync.py")

    def stop_hook_pending(self, runtime: dict[str, object]) -> list[str]:
        stop_hook = load_module("test_memory_sync_stop_hook_push", "agent_memory_stop_hook.py")
        stop_hook.GIT_ROOT = self.fixture.local
        stop_hook.VAULT_ROOT = self.fixture.vault
        stop_hook.STATE_DB = runtime["state_db"]
        stop_hook.LOG_PATH = runtime["closeout_log"]
        return stop_hook.pending_paths()

    def test_push_failed_after_rebase_keeps_head_after_and_observations_clean(self) -> None:
        runtime = self.fixture.make_runtime(self.tmp / "runtime-rebase-fail", auto_push=True)
        peer_head = self.peer_commit_new_file("rebase-fail.md")
        self.touch_local_note("Local change before a rejected retry push.")
        git(self.fixture.local, "add", str(self.fixture.note_rel))
        git(self.fixture.local, "commit", "-qm", "local commit before rejected push")
        sync = self.load_sync()
        real_run_git = sync._run_git
        push_attempts: list[int] = []

        def flaky_run_git(repo_root, args, *, timeout):
            if args and args[0] == "push":
                push_attempts.append(len(push_attempts) + 1)
                if len(push_attempts) == 2:
                    # Rebase succeeded but the second push is rejected again.
                    return {
                        "ok": False,
                        "returncode": 1,
                        "stdout": "",
                        "stderr": "! [rejected] main -> main (non-fast-forward)",
                    }
            return real_run_git(repo_root, args, timeout=timeout)

        with mock.patch.object(sync, "_run_git", side_effect=flaky_run_git):
            result = sync.push_vault(
                self.fixture.local,
                self.fixture.vault,
                runtime["root"],
                remote="origin",
                branch=self.fixture.branch,
                timeout=10,
                state_db=runtime["state_db"],
            )
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["rebased"], result)
        self.assertEqual(result["detail"], "push_failed_after_rebase")
        self.assertEqual(len(push_attempts), 2)
        rebased_head = git(self.fixture.local, "rev-parse", "HEAD")
        self.assertNotEqual(rebased_head, peer_head)
        self.assertEqual(result["head_after"], rebased_head)
        self.assertEqual(len(result["pulled_files"]), 1)
        self.assertEqual(result["observed_count"], 1)
        self.assertTrue(result["index_ok"], result)

        # Closeout must stay "ok" and advance the observed baseline to the
        # post-rebase HEAD even though the push itself failed.
        self.touch_local_note("Local change committed by closeout.")
        completed = self.closeout(runtime=runtime)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok", payload)
        final_head = git(self.fixture.local, "rev-parse", "HEAD")
        self.assertEqual(payload["git_head_after"], final_head)
        self.assertEqual(payload["git_observed_through"], final_head)
        self.assertEqual(self.stop_hook_pending(runtime), [])

    def test_push_rebase_refreshes_sqlite_index(self) -> None:
        runtime = self.fixture.make_runtime(self.tmp / "runtime-rebase-index", auto_push=True)
        # memory_files only indexes agent/case-candidates, agent/cases and
        # agent/skill-candidates files whose frontmatter declares a known
        # memory_type, so the peer file must live there and carry one.
        rel = Path("AgentMemory") / "agent" / "case-candidates" / "rebase-index.md"
        target = self.fixture.peer_vault / "agent" / "case-candidates" / "rebase-index.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "---\nmemory_type: \"agent_case_candidate\"\ncase_key: \"rebase-index\"\n---\n\n"
            "# Rebase index note\n\nrebase-index.md\n",
            encoding="utf-8",
        )
        git(self.fixture.peer, "add", str(rel))
        git(self.fixture.peer, "commit", "-qm", "peer commit with frontmatter")
        git(self.fixture.peer, "push", "-q", "origin", self.fixture.branch)
        self.touch_local_note("Local change that forces a rebase on push.")
        git(self.fixture.local, "add", str(self.fixture.note_rel))
        git(self.fixture.local, "commit", "-qm", "local commit before rebase")
        sync = self.load_sync()
        result = sync.push_vault(
            self.fixture.local,
            self.fixture.vault,
            runtime["root"],
            remote="origin",
            branch=self.fixture.branch,
            timeout=10,
            state_db=runtime["state_db"],
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["rebased"], result)
        self.assertTrue(result["index_ok"], result)
        self.assertEqual(len(result["pulled_files"]), 1)
        self.assertEqual(
            git(self.fixture.remote, "rev-parse", self.fixture.branch),
            git(self.fixture.local, "rev-parse", "HEAD"),
        )
        pulled = (self.fixture.vault / "agent" / "case-candidates" / "rebase-index.md").resolve()
        with sqlite3.connect(runtime["state_db"]) as conn:
            rows = {
                str(row[0])
                for row in conn.execute("SELECT path FROM memory_files")
            }
        self.assertIn(str(pulled), rows, sorted(rows))


class PullBranchAndEncodingTests(MemorySyncBase):
    def load_sync(self):
        return load_module("test_memory_sync_module_branch", "agent_memory_sync.py")

    def test_pull_without_upstream_uses_current_branch(self) -> None:
        runtime = self.fixture.make_runtime(self.tmp / "runtime-noupstream", branch="")
        git(self.fixture.local, "branch", "--unset-upstream")
        self.assertEqual(git(self.fixture.local, "rev-parse", "--abbrev-ref", "@{upstream}", check=False), "")
        peer_head = self.peer_commit_new_file("no-upstream.md")
        sync = self.load_sync()
        result = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            runtime["root"],
            remote="origin",
            branch="",
            timeout=10,
            force=True,
            state_db=runtime["state_db"],
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["updated"], result)
        self.assertEqual(result["head_after"], peer_head)
        self.assertEqual(git(self.fixture.local, "rev-parse", "HEAD"), peer_head)

    def test_pull_chinese_filename_observes_cleanly(self) -> None:
        sync = self.load_sync()
        peer_head = self.peer_commit_new_file("跨机同步测试.md")
        result = sync.pull_vault(
            self.fixture.local,
            self.fixture.vault,
            self.runtime["root"],
            remote="origin",
            branch=self.fixture.branch,
            timeout=10,
            force=True,
            state_db=self.runtime["state_db"],
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["updated"], result)
        self.assertEqual(result["head_after"], peer_head)
        self.assertEqual(result["observed_count"], 1, result)
        pulled = self.fixture.vault / "项目" / "跨机同步测试.md"
        self.assertTrue(pulled.is_file())
        self.assertIn("跨机同步测试.md", pulled.read_text(encoding="utf-8"))
        with sqlite3.connect(self.runtime["state_db"]) as conn:
            rows = {
                str(row[0]): str(row[1])
                for row in conn.execute(
                    "SELECT path, git_commit FROM memory_file_observations"
                )
            }
        self.assertEqual(rows.get(str(pulled.resolve())), peer_head, rows)
        stop_hook = load_module("test_memory_sync_stop_hook_cn", "agent_memory_stop_hook.py")
        stop_hook.GIT_ROOT = self.fixture.local
        stop_hook.VAULT_ROOT = self.fixture.vault
        stop_hook.STATE_DB = self.runtime["state_db"]
        stop_hook.LOG_PATH = self.runtime["closeout_log"]
        self.assertEqual(stop_hook.pending_paths(), [])


if __name__ == "__main__":
    unittest.main()
