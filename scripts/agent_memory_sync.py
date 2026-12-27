#!/usr/bin/env python3
"""Cross-machine Git sync helpers for the Agent Memory Vault.

All operations are fail-open: a network, Git, or state problem must never block
local memory recall, closeout, or session startup. Defaults are disabled so
existing installs and tests keep their offline behavior until explicitly opted
in through ``[sync]`` / ``[closeout] auto_push`` configuration.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from agent_memory_env import env_value, resolve_config_path
from agent_memory_lock import try_lock, unlock


RUNTIME_ROOT = Path(__file__).resolve().parents[1]
INDEX_SCRIPT = RUNTIME_ROOT / "scripts" / "agent_memory_index.py"
TRUE_VALUES = {"1", "true", "yes", "on"}
NON_FAST_FORWARD_RE = re.compile(
    r"non-fast-forward|fetch first|Updates were rejected",
    re.IGNORECASE,
)


def _bool_setting(name: str) -> bool:
    raw = str(env_value(name, "") or "").strip().lower()
    return raw in TRUE_VALUES


def _int_setting(name: str, default: int, *, minimum: int) -> int:
    raw = str(env_value(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else minimum


def is_auto_push_enabled() -> bool:
    return _bool_setting("AUTO_PUSH")


def is_auto_pull_enabled() -> bool:
    return _bool_setting("AUTO_PULL")


def sync_remote() -> str:
    return str(env_value("SYNC_REMOTE", "") or "").strip() or "origin"


def sync_branch() -> str:
    return str(env_value("SYNC_BRANCH", "") or "").strip()


def sync_pull_min_interval_seconds() -> int:
    return _int_setting("SYNC_PULL_MIN_INTERVAL_SECONDS", 60, minimum=0)


def sync_timeout_seconds() -> int:
    value = _int_setting("SYNC_TIMEOUT_SECONDS", 15, minimum=1)
    return max(value, 1)


def resolve_sync_roots(default_vault_root: Path | None = None) -> tuple[Path, Path, Path]:
    """Resolve (repo_root, vault_root, config_root) from env/TOML at call time."""
    vault_default = default_vault_root or (RUNTIME_ROOT / "templates" / "vault")
    vault_root = resolve_config_path(env_value("ROOT", str(vault_default)))

    def find_git_root() -> Path:
        for candidate in (vault_root, *vault_root.parents):
            if (candidate / ".git").exists():
                return candidate.resolve()
        return vault_root.parent.resolve()

    repo_root = resolve_config_path(env_value("GIT_ROOT", str(find_git_root())))
    config_root = resolve_config_path(env_value("CONFIG_ROOT", "$HOME/.config/agent-memory"))
    return repo_root, vault_root, config_root


def _state_db_path(config_root: Path, override: Path | None = None) -> Path:
    if override is not None:
        return resolve_config_path(str(override))
    return resolve_config_path(
        env_value("STATE_DB", str(config_root / "state.sqlite"))
    )


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return env


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    timeout: int,
) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=max(int(timeout), 1),
            env=_git_env(),
            check=False,
        )
        return {
            "ok": completed.returncode == 0,
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": 124,
            "stdout": exc.stdout if isinstance(exc.stdout, str) else "",
            "stderr": f"timeout after {timeout}s",
        }
    except OSError as exc:
        return {"ok": False, "returncode": 127, "stdout": "", "stderr": str(exc)}


def _git_dir(repo_root: Path, timeout: int) -> Path | None:
    result = _run_git(repo_root, ["rev-parse", "--git-dir"], timeout=timeout)
    if not result["ok"]:
        return None
    raw = str(result["stdout"]).strip()
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    return candidate


def _merge_or_rebase_in_progress(repo_root: Path, timeout: int) -> bool:
    git_dir = _git_dir(repo_root, timeout)
    if git_dir is None:
        return False
    return any(
        (git_dir / marker).exists()
        for marker in ("rebase-merge", "rebase-apply", "MERGE_HEAD")
    )


def _append_log(config_root: Path, record: dict[str, Any]) -> None:
    try:
        path = Path(config_root) / "logs" / "sync.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "time": _utc_now(),
            **record,
        }
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception:
        return


def _log_record(
    config_root: Path,
    *,
    action: str,
    result: dict[str, Any],
    head_before: str = "",
    head_after: str = "",
    duration_ms: int = 0,
    updated_count: int = 0,
) -> None:
    _append_log(
        config_root,
        {
            "action": action,
            "ok": bool(result.get("ok")),
            "skipped": bool(result.get("skipped", False)),
            "detail": str(result.get("detail", ""))[:120],
            "head_before": head_before,
            "head_after": head_after,
            "duration_ms": duration_ms,
            "updated_count": updated_count,
        },
    )


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _stamp_path(config_root: Path) -> Path:
    return Path(config_root) / "hooks" / "sync-pull-stamp.json"


def _read_stamp(config_root: Path) -> float:
    try:
        payload = json.loads(_stamp_path(config_root).read_text(encoding="utf-8"))
        return float(payload.get("last_attempt", 0))
    except (OSError, ValueError, TypeError):
        return 0.0


def _write_stamp(config_root: Path) -> None:
    try:
        path = _stamp_path(config_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"last_attempt": time.time()}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        return


@contextmanager
def _sync_lock(config_root: Path) -> Iterator[bool]:
    handle = None
    locked = False
    try:
        lock_path = Path(config_root) / "locks" / "sync.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+", encoding="utf-8")
        locked = try_lock(handle)
    except OSError:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        yield False
        return
    try:
        yield locked
    finally:
        if handle is not None:
            if locked:
                try:
                    unlock(handle)
                except OSError:
                    pass
            try:
                handle.close()
            except OSError:
                pass


def _dirty_paths(repo_root: Path, timeout: int) -> set[str]:
    result = _run_git(
        repo_root,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        timeout=timeout,
    )
    if not result["ok"]:
        return set()
    tokens = str(result["stdout"]).split("\0")
    dirty: set[str] = set()
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry or len(entry) < 4:
            continue
        status = entry[:2]
        repo_path = entry[3:]
        if repo_path:
            dirty.add(_norm(repo_root / repo_path))
        if "R" in status or "C" in status:
            # Renames/copies carry the original path as the next token.
            index += 1
    return dirty


def _head(repo_root: Path, timeout: int) -> str:
    result = _run_git(repo_root, ["rev-parse", "--verify", "HEAD"], timeout=timeout)
    if not result["ok"]:
        return ""
    return str(result["stdout"]).strip().lower()


def _current_branch(repo_root: Path, timeout: int) -> str:
    result = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=timeout)
    if not result["ok"]:
        return ""
    branch = str(result["stdout"]).strip()
    return "" if branch == "HEAD" else branch


def _remote_exists(repo_root: Path, remote: str, timeout: int) -> bool:
    result = _run_git(repo_root, ["remote", "get-url", remote], timeout=timeout)
    return bool(result["ok"] and str(result["stdout"]).strip())


def _vault_relative(repo_root: Path, vault_root: Path, repo_path: str) -> Path | None:
    candidate = (repo_root / repo_path).resolve(strict=False)
    try:
        candidate.relative_to(vault_root.resolve(strict=False))
    except ValueError:
        return None
    return candidate


def _changed_pulled_files(
    repo_root: Path,
    vault_root: Path,
    head_before: str,
    head_after: str,
    timeout: int,
) -> list[Path]:
    result = _run_git(
        repo_root,
        ["diff", "--name-only", "-z", head_before, head_after],
        timeout=timeout,
    )
    if not result["ok"]:
        return []
    dirty = _dirty_paths(repo_root, timeout)
    pulled: list[Path] = []
    seen: set[str] = set()
    for repo_path in str(result["stdout"]).split("\0"):
        if not repo_path:
            continue
        candidate = _vault_relative(repo_root, vault_root, repo_path)
        if candidate is None:
            continue
        if candidate.suffix.lower() != ".md":
            continue
        if candidate.is_symlink() or not candidate.is_file():
            continue
        key = _norm(candidate)
        if key in dirty or key in seen:
            continue
        seen.add(key)
        pulled.append(candidate)
    return pulled


@contextmanager
def _claim_context(
    repo_root: Path,
    vault_root: Path,
    state_db: Path,
) -> Iterator[Any]:
    import agent_memory_claim as claim  # noqa: PLC0415

    saved = (claim.GIT_ROOT, claim.VAULT_ROOT, claim.STATE_DB)
    claim.GIT_ROOT = Path(repo_root)
    claim.VAULT_ROOT = Path(vault_root)
    claim.STATE_DB = Path(state_db)
    try:
        yield claim
    finally:
        claim.GIT_ROOT, claim.VAULT_ROOT, claim.STATE_DB = saved


def rebind_observations(
    repo_root: Path,
    vault_root: Path,
    config_root: Path,
    paths: list[Path] | list[str],
    *,
    commit: str,
    session_id: str,
    actor: str,
    state_db: Path | None = None,
) -> int:
    """Record commit-bound observations for clean vault files at ``commit``."""
    try:
        repo_root = Path(repo_root)
        vault_root = Path(vault_root)
        resolved = _run_git(
            repo_root,
            ["rev-parse", "--verify", f"{commit}^{{commit}}"],
            timeout=sync_timeout_seconds(),
        )
        if not resolved["ok"]:
            return 0
        resolved_commit = str(resolved["stdout"]).strip().lower()
        if not resolved_commit:
            return 0
        dirty = _dirty_paths(repo_root, sync_timeout_seconds())
        vault_resolved = vault_root.resolve(strict=False)
        clean_paths: list[Path] = []
        bindings: dict[str, dict[str, str]] = {}
        for raw_path in paths:
            candidate = Path(os.path.abspath(str(Path(raw_path).expanduser())))
            try:
                rel_vault = candidate.relative_to(vault_resolved)
            except ValueError:
                try:
                    rel_vault = candidate.resolve(strict=False).relative_to(vault_resolved)
                except ValueError:
                    continue
                candidate = candidate.resolve(strict=False)
            if candidate.suffix.lower() != ".md":
                continue
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if _norm(candidate) in dirty:
                continue
            try:
                repo_path = candidate.relative_to(repo_root.resolve(strict=False)).as_posix()
            except ValueError:
                continue
            blob = _run_git(
                repo_root,
                ["rev-parse", "--verify", f"{resolved_commit}:{repo_path}"],
                timeout=sync_timeout_seconds(),
            )
            blob_oid = str(blob["stdout"]).strip().lower() if blob["ok"] else ""
            if not blob_oid:
                continue
            try:
                raw_bytes = candidate.read_bytes()
            except OSError:
                continue
            bindings[str(candidate)] = {
                "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "git_commit": resolved_commit,
                "git_blob_oid": blob_oid,
            }
            clean_paths.append(candidate)
        if not clean_paths:
            return 0
        db_path = _state_db_path(Path(config_root), state_db)
        with _claim_context(repo_root, vault_root, db_path) as claim:
            try:
                return claim.record_file_observations(
                    session_id,
                    actor,
                    clean_paths,
                    committed_bindings=bindings,
                )
            except (OSError, ValueError):
                # Retry per-file so one raced file does not drop the rest.
                observed = 0
                for candidate in clean_paths:
                    try:
                        observed += claim.record_file_observations(
                            session_id,
                            actor,
                            [candidate],
                            committed_bindings={str(candidate): bindings[str(candidate)]},
                        )
                    except (OSError, ValueError):
                        continue
                return observed
    except Exception:
        return 0


def _refresh_index(
    repo_root: Path,
    vault_root: Path,
    config_root: Path,
    state_db: Path,
    timeout: int,
) -> bool:
    if not INDEX_SCRIPT.is_file():
        return False
    env = _git_env()
    env["AGENT_MEMORY_ROOT"] = str(vault_root)
    env["AGENT_MEMORY_STATE_DB"] = str(state_db)
    env["AGENT_MEMORY_CONFIG_ROOT"] = str(config_root)
    env["AGENT_MEMORY_GIT_ROOT"] = str(repo_root)
    try:
        completed = subprocess.run(
            [sys.executable, str(INDEX_SCRIPT), "--init", "--scan"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=max(min(int(timeout), 30), 1),
            env=env,
            check=False,
        )
        index_ok = completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        index_ok = False
    evolution_script = RUNTIME_ROOT / "scripts" / "agent_memory_evolution.py"
    if evolution_script.is_file():
        try:
            subprocess.run(
                [sys.executable, str(evolution_script), "--init", "--scan"],
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=max(min(int(timeout), 30), 1),
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    return index_ok


def _abort_rebase_if_needed(repo_root: Path, timeout: int) -> bool:
    git_dir = _git_dir(repo_root, timeout)
    if git_dir is None:
        return False
    in_progress = any(
        (git_dir / marker).exists()
        for marker in ("rebase-merge", "rebase-apply")
    )
    if not in_progress:
        return False
    _run_git(repo_root, ["rebase", "--abort"], timeout=timeout)
    return True


def pull_vault(
    repo_root: Path | str,
    vault_root: Path | str,
    config_root: Path | str,
    *,
    remote: str | None = None,
    branch: str | None = None,
    timeout: int | None = None,
    min_interval_seconds: int | None = None,
    force: bool = False,
    refresh_index: bool = True,
    observe_pulled: bool = True,
    state_db: Path | str | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    repo_root = Path(repo_root)
    vault_root = Path(vault_root)
    config_root = Path(config_root)
    timeout = int(timeout if timeout is not None else sync_timeout_seconds())
    timeout = max(timeout, 1)
    deadline = started + timeout

    def remaining_timeout() -> int:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0
        return min(timeout, max(1, int(remaining)))
    interval = (
        int(min_interval_seconds)
        if min_interval_seconds is not None
        else sync_pull_min_interval_seconds()
    )
    remote_name = (remote if remote is not None else sync_remote()) or "origin"
    branch_name = branch if branch is not None else sync_branch()
    head_before = ""
    result: dict[str, Any] = {}

    def finish(payload: dict[str, Any], *, head_after: str = "", updated: int = 0) -> dict[str, Any]:
        duration_ms = round((time.monotonic() - started) * 1000)
        _log_record(
            config_root,
            action="pull",
            result=payload,
            head_before=head_before,
            head_after=head_after,
            duration_ms=duration_ms,
            updated_count=updated,
        )
        return payload

    try:
        if not force and interval > 0:
            last = _read_stamp(config_root)
            if last and (time.time() - last) < interval:
                return finish({"ok": True, "skipped": True, "detail": "throttled"})
        if not repo_root.exists():
            return finish({"ok": True, "skipped": True, "detail": "no_repo"})
        with _sync_lock(config_root) as locked:
            if not locked:
                return finish({"ok": True, "skipped": True, "detail": "lock_busy"})
            budget = remaining_timeout()
            if budget <= 0:
                return finish({"ok": False, "skipped": False, "detail": "timeout"})
            if _merge_or_rebase_in_progress(repo_root, budget):
                return finish(
                    {"ok": False, "skipped": True, "detail": "merge_or_rebase_in_progress"}
                )
            budget = remaining_timeout()
            if budget <= 0:
                return finish({"ok": False, "skipped": False, "detail": "timeout"})
            if not _remote_exists(repo_root, remote_name, budget):
                return finish({"ok": True, "skipped": True, "detail": "no_remote"})
            budget = remaining_timeout()
            if budget <= 0:
                return finish({"ok": False, "skipped": False, "detail": "timeout"})
            head_before = _head(repo_root, budget)
            # Stamp the attempt before any network work so an offline remote is
            # still throttled on subsequent SessionStart calls.
            _write_stamp(config_root)
            pull_args = ["pull", "--rebase", "--autostash", remote_name]
            if branch_name:
                pull_args.append(branch_name)
            else:
                budget = remaining_timeout()
                if budget <= 0:
                    return finish({"ok": False, "skipped": False, "detail": "timeout"})
                current = _current_branch(repo_root, budget)
                if current:
                    pull_args.append(current)
                # Detached HEAD: let Git use the remote's configured upstream.
            budget = remaining_timeout()
            if budget <= 0:
                return finish({"ok": False, "skipped": False, "detail": "timeout"})
            pull = _run_git(repo_root, pull_args, timeout=budget)
            if not pull["ok"]:
                abort_budget = remaining_timeout()
                _abort_rebase_if_needed(repo_root, abort_budget or 1)
                return finish(
                    {
                        "ok": False,
                        "skipped": False,
                        "detail": "pull_failed",
                        "stderr": str(pull["stderr"])[:500],
                    }
                )
            budget = remaining_timeout()
            if budget <= 0:
                return finish({"ok": False, "skipped": False, "detail": "timeout"})
            head_after = _head(repo_root, budget)
            if head_after == head_before:
                return finish(
                    {
                        "ok": True,
                        "skipped": False,
                        "updated": False,
                        "head_before": head_before,
                        "head_after": head_after,
                        "detail": "up_to_date",
                    },
                    head_after=head_after,
                )
            budget = remaining_timeout()
            pulled = _changed_pulled_files(
                repo_root, vault_root, head_before, head_after, budget or 1
            )
            observed_count = 0
            if observe_pulled and pulled:
                observed_count = rebind_observations(
                    repo_root,
                    vault_root,
                    config_root,
                    pulled,
                    commit=head_after,
                    session_id="remote-sync",
                    actor="remote-sync",
                    state_db=Path(state_db) if state_db is not None else None,
                )
            index_ok = False
            if refresh_index:
                budget = remaining_timeout()
                if budget > 0:
                    index_ok = _refresh_index(
                        repo_root,
                        vault_root,
                        config_root,
                        _state_db_path(config_root, Path(state_db) if state_db is not None else None),
                        budget,
                    )
            payload = {
                "ok": True,
                "skipped": False,
                "updated": True,
                "head_before": head_before,
                "head_after": head_after,
                "pulled_files": [str(path) for path in pulled],
                "observed_count": observed_count,
                "index_ok": index_ok,
            }
            return finish(payload, head_after=head_after, updated=len(pulled))
    except Exception:
        return finish({"ok": False, "skipped": False, "detail": "exception"})


def push_vault(
    repo_root: Path | str,
    vault_root: Path | str | None = None,
    config_root: Path | str | None = None,
    *,
    remote: str | None = None,
    branch: str | None = None,
    timeout: int | None = None,
    retry_rebase: bool = True,
    state_db: Path | str | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    repo_root = Path(repo_root)
    vault_path = Path(vault_root) if vault_root is not None else None
    config_path = Path(config_root) if config_root is not None else None
    timeout = max(int(timeout if timeout is not None else sync_timeout_seconds()), 1)
    remote_name = (remote if remote is not None else sync_remote()) or "origin"
    branch_name = branch if branch is not None else sync_branch()
    head_before = ""
    result: dict[str, Any] = {}

    def finish(payload: dict[str, Any], *, head_after: str = "", updated: int = 0) -> dict[str, Any]:
        duration_ms = round((time.monotonic() - started) * 1000)
        if config_path is not None:
            _log_record(
                config_path,
                action="push",
                result=payload,
                head_before=head_before,
                head_after=head_after,
                duration_ms=duration_ms,
                updated_count=updated,
            )
        return payload

    try:
        if not repo_root.exists():
            return finish({"ok": True, "skipped": True, "detail": "no_repo"})
        if not _remote_exists(repo_root, remote_name, timeout):
            return finish({"ok": True, "skipped": True, "detail": "no_remote"})
        head_before = _head(repo_root, timeout)
        target = branch_name or "HEAD"
        push = _run_git(repo_root, ["push", remote_name, target], timeout=timeout)
        if push["ok"]:
            head_after = _head(repo_root, timeout)
            return finish(
                {
                    "ok": True,
                    "skipped": False,
                    "pushed": True,
                    "head_after": head_after,
                    "detail": "pushed",
                },
                head_after=head_after,
            )
        stderr_text = str(push["stderr"])
        if retry_rebase and NON_FAST_FORWARD_RE.search(stderr_text):
            if vault_path is None or config_path is None:
                return finish(
                    {
                        "ok": False,
                        "skipped": False,
                        "rebased": False,
                        "detail": "rebase_requires_vault_and_config",
                        "stderr": stderr_text[:500],
                    }
                )
            pull = pull_vault(
                repo_root,
                vault_path,
                config_path,
                remote=remote_name,
                branch=branch_name or None,
                timeout=timeout,
                force=True,
                refresh_index=False,
                observe_pulled=False,
                state_db=state_db,
            )
            if not pull.get("ok") or pull.get("skipped"):
                return finish(
                    {
                        "ok": False,
                        "skipped": False,
                        "rebased": False,
                        "detail": f"rebase_pull_failed:{pull.get('detail', '')}",
                        "stderr": str(pull.get("stderr", stderr_text))[:500],
                    }
                )
            head_after_pull = _head(repo_root, timeout)
            pulled_files = [
                Path(item) for item in (pull.get("pulled_files") or []) if isinstance(item, str)
            ]
            retry = _run_git(repo_root, ["push", remote_name, target], timeout=timeout)
            if not retry["ok"]:
                observed = 0
                if pulled_files:
                    observed = rebind_observations(
                        repo_root,
                        vault_path,
                        config_path,
                        pulled_files,
                        commit=head_after_pull,
                        session_id="remote-sync",
                        actor="remote-sync",
                        state_db=Path(state_db) if state_db is not None else None,
                    )
                index_ok = _refresh_index(
                    repo_root,
                    vault_path,
                    config_path,
                    _state_db_path(config_path, Path(state_db) if state_db is not None else None),
                    timeout,
                )
                return finish(
                    {
                        "ok": False,
                        "skipped": False,
                        "rebased": True,
                        "detail": "push_failed_after_rebase",
                        "stderr": str(retry["stderr"])[:500],
                        "head_after": head_after_pull,
                        "pulled_files": [str(path) for path in pulled_files],
                        "observed_count": observed,
                        "index_ok": index_ok,
                    },
                    head_after=head_after_pull,
                    updated=len(pulled_files),
                )
            head_after = _head(repo_root, timeout)
            observed = 0
            if pulled_files:
                observed = rebind_observations(
                    repo_root,
                    vault_path,
                    config_path,
                    pulled_files,
                    commit=head_after,
                    session_id="remote-sync",
                    actor="remote-sync",
                    state_db=Path(state_db) if state_db is not None else None,
                )
            index_ok = False
            if pulled_files:
                index_ok = _refresh_index(
                    repo_root,
                    vault_path,
                    config_path,
                    _state_db_path(config_path, Path(state_db) if state_db is not None else None),
                    timeout,
                )
            return finish(
                {
                    "ok": True,
                    "skipped": False,
                    "rebased": True,
                    "pushed": True,
                    "head_after": head_after,
                    "pulled_files": [str(path) for path in pulled_files],
                    "observed_count": observed,
                    "index_ok": index_ok,
                    "detail": "rebased_and_pushed",
                },
                head_after=head_after,
                updated=len(pulled_files),
            )
        return finish(
            {
                "ok": False,
                "skipped": False,
                "rebased": False,
                "detail": "push_failed",
                "stderr": stderr_text[:500],
            }
        )
    except Exception:
        return finish({"ok": False, "skipped": False, "detail": "exception"})


def status_vault(
    repo_root: Path | str,
    vault_root: Path | str | None = None,
    config_root: Path | str | None = None,
    *,
    remote: str | None = None,
    branch: str | None = None,
    timeout: int | None = None,
) -> dict[str, Any]:
    repo_root = Path(repo_root)
    timeout = max(int(timeout if timeout is not None else sync_timeout_seconds()), 1)
    remote_name = (remote if remote is not None else sync_remote()) or "origin"
    branch_name = branch if branch is not None else sync_branch()
    try:
        head = _head(repo_root, timeout)
        has_remote = _remote_exists(repo_root, remote_name, timeout)
        current = _current_branch(repo_root, timeout)
        in_progress = _merge_or_rebase_in_progress(repo_root, timeout)
        return {
            "ok": True,
            "repo_root": str(repo_root),
            "vault_root": str(vault_root) if vault_root is not None else "",
            "config_root": str(config_root) if config_root is not None else "",
            "remote": remote_name,
            "remote_exists": has_remote,
            "branch": branch_name or current,
            "head": head,
            "merge_or_rebase_in_progress": in_progress,
            "auto_pull": is_auto_pull_enabled(),
            "auto_push": is_auto_push_enabled(),
            "pull_min_interval_seconds": sync_pull_min_interval_seconds(),
            "timeout_seconds": sync_timeout_seconds(),
        }
    except Exception:
        return {"ok": False, "detail": "exception"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Agent Memory Vault Git sync.")
    parser.add_argument("action", choices=("pull", "push", "status"))
    parser.add_argument("--force", action="store_true", help="Ignore pull throttle.")
    parser.add_argument("--no-index", action="store_true", help="Skip SQLite index refresh after pull.")
    parser.add_argument("--no-rebase", action="store_true", help="Do not pull --rebase on push rejection.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    parser.add_argument("--remote", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--timeout", type=int, default=None)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    repo_root, vault_root, config_root = resolve_sync_roots()
    if args.action == "pull":
        result = pull_vault(
            repo_root,
            vault_root,
            config_root,
            remote=args.remote,
            branch=args.branch,
            timeout=args.timeout,
            force=args.force,
            refresh_index=not args.no_index,
        )
    elif args.action == "push":
        result = push_vault(
            repo_root,
            vault_root,
            config_root,
            remote=args.remote,
            branch=args.branch,
            timeout=args.timeout,
            retry_rebase=not args.no_rebase,
        )
    else:
        result = status_vault(
            repo_root,
            vault_root,
            config_root,
            remote=args.remote,
            branch=args.branch,
            timeout=args.timeout,
        )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"sync action={args.action} ok={result.get('ok')} "
            f"skipped={result.get('skipped', False)} detail={result.get('detail', '')}"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        raise SystemExit(0)
