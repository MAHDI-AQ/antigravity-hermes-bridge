"""Hardened swarm-scoped git worktree creation, diff inspection, removal, and pruning."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Any

import store
import win_launcher

_SLUG_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@^{}~+-]{0,200}$")
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")
_REPO_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}

_SAFE_GIT_CONFIG_FLAGS: tuple[str, ...] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "diff.external=",
)


def _repo_lock(repo_root: str | Path) -> asyncio.Lock:
    """Return a per-event-loop, per-repo asyncio.Lock for serializing mutating git worktree ops."""
    loop = asyncio.get_running_loop()
    key = (id(loop), os.path.normcase(store.assert_safe_local_path(repo_root)))
    lock = _REPO_LOCKS.get(key)
    if lock is None:
        if len(_REPO_LOCKS) > 256:
            _REPO_LOCKS.clear()
        lock = asyncio.Lock()
        _REPO_LOCKS[key] = lock
    return lock


@dataclass(frozen=True)
class WorktreeInfo:
    """Metadata describing a provisioned swarm-scoped git worktree."""

    repo_root: str
    worktree_path: str
    branch: str
    created: bool = True
    swarm_id: str = "default"


def _sanitize_slug(raw: str, *, default: str = "worker") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", str(raw or "").strip()).strip("-.")
    cleaned = cleaned[:48].strip("-.")
    if not cleaned or cleaned.lower() in store.db_mod._WIN_RESERVED_DEVICE_NAMES:
        return default
    return cleaned


def _resolve_swarm_slug(swarm_id: str | None) -> str:
    raw = str(swarm_id or os.environ.get("HERMES_A2A_SWARM_ID") or "").strip()
    clean = store.sanitize_swarm_id(raw)
    if clean:
        return clean
    return "default"


def _validate_git_ref(ref: str, *, label: str = "base_ref") -> str:
    s = str(ref or "").strip()
    if not s or s.startswith("-") or ".." in s or "@{" in s or "\x00" in s or not _SAFE_REF_RE.match(s):
        raise ValueError(f"Unsafe git {label}: {ref!r}")
    return s


def _validate_branch_name(branch: str) -> str:
    s = str(branch or "").strip()
    if (
        not s
        or s.startswith("-")
        or s.startswith("/")
        or s.endswith("/")
        or s.endswith(".lock")
        or ".." in s
        or "//" in s
        or "\x00" in s
        or not _SAFE_BRANCH_RE.match(s)
    ):
        raise ValueError(f"Unsafe git branch name: {branch!r}")
    return s


def _verify_worktree_containment(
    repo_root: Path,
    worktree_path: str | Path,
    *,
    swarm_id: str | None = None,
) -> tuple[Path, Path, str]:
    """Validate pre-resolve safety and verify `worktree_path` lives strictly inside `<repo_root>/.worktrees/<swarm_id>/`."""
    wt_norm = store.assert_safe_local_path(worktree_path)
    wt_path = Path(wt_norm)
    wt_base = repo_root / ".worktrees"

    if swarm_id and str(swarm_id).strip():
        clean_swarm = _resolve_swarm_slug(swarm_id)
    else:
        # Infer swarm_id ONLY when worktree_path is strictly `<repo>/.worktrees/<swarm_id>/<worker_name>`
        try:
            rel = Path(os.path.realpath(wt_norm)).relative_to(Path(os.path.realpath(wt_base)))
        except (ValueError, OSError) as exc:
            raise ValueError(f"Worktree path is outside repository .worktrees/: {worktree_path!r}") from exc
        if len(rel.parts) != 2:
            raise ValueError(
                f"Worktree path must be scoped as .worktrees/<swarm_id>/<worker_name>: {worktree_path!r}"
            )
        clean_swarm = store.sanitize_swarm_id(rel.parts[0])
        if not clean_swarm:
            raise ValueError(f"Invalid swarm_id segment in worktree path: {worktree_path!r}")

    swarm_wt_root = wt_base / clean_swarm
    if not store.is_path_within(wt_path, [swarm_wt_root]):
        raise ValueError(f"Worktree path {wt_norm!r} escapes allowed root {swarm_wt_root}")
    try:
        if os.path.normcase(os.path.realpath(wt_path)) == os.path.normcase(os.path.realpath(swarm_wt_root)):
            raise ValueError(f"Refusing to operate on swarm worktree root directory itself: {wt_norm!r}")
    except OSError as exc:
        raise ValueError(f"Unable to verify worktree containment for {wt_norm!r}: {exc}") from exc
    return wt_path, swarm_wt_root, clean_swarm


async def _run_git(
    cwd: str | Path,
    *git_args: str,
    timeout: float = 20.0,
) -> tuple[int, bytes, bytes]:
    safe_cwd = store.assert_safe_local_path(cwd)
    proc = await asyncio.create_subprocess_exec(
        "git",
        *_SAFE_GIT_CONFIG_FLAGS,
        *git_args,
        cwd=safe_cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **win_launcher.hidden_subprocess_kwargs(new_process_group=True),
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return int(proc.returncode or 0), out_b, err_b
    except asyncio.CancelledError:
        await win_launcher.kill_process_tree(proc)
        raise
    except (asyncio.TimeoutError, TimeoutError):
        await win_launcher.kill_process_tree(proc)
        return -1, b"", f"git {' '.join(git_args[:2])} timed out after {timeout:.1f}s".encode("utf-8")


async def resolve_repo_root(workdir: str | Path, *, timeout: float = 10.0) -> Path:
    """Resolve the git repository top-level root for `workdir`, validating path safety BEFORE resolve()."""
    norm = store.assert_safe_local_path(workdir)
    if not norm or not Path(norm).is_dir():
        raise ValueError(f"worktree requires an existing directory (got: {workdir!r}).")
    rc, out_b, _ = await _run_git(norm, "rev-parse", "--show-toplevel", timeout=timeout)
    if rc != 0:
        raise ValueError(f"worktree requires a git repository directory (got: {workdir!r}).")
    root_str = out_b.decode("utf-8", errors="replace").strip()
    if not root_str:
        raise ValueError(f"Could not determine git repository root for: {workdir!r}.")
    return Path(store.assert_safe_local_path(root_str))


async def create_worktree(
    workdir: str | Path,
    name_or_id: str,
    *,
    swarm_id: str | None = None,
    base_ref: str = "HEAD",
    prefix: str = "swarm",
    timeout: float = 30.0,
) -> WorktreeInfo:
    """Create or reuse an isolated swarm-scoped git worktree at `<repo_root>/.worktrees/<swarm_id>/<worker_name>`."""
    repo_root = await resolve_repo_root(workdir, timeout=min(10.0, timeout))
    safe_ref = _validate_git_ref(base_ref, label="base_ref")
    clean_swarm = _resolve_swarm_slug(swarm_id)
    slug = _sanitize_slug(name_or_id, default="worker")
    clean_prefix = _sanitize_slug(prefix, default="swarm")

    swarm_wt_root = repo_root / ".worktrees" / clean_swarm
    wt_dir = swarm_wt_root / slug
    branch = _validate_branch_name(f"{clean_prefix}/{clean_swarm}/{slug}")
    swarm_wt_root.mkdir(parents=True, exist_ok=True)
    _verify_worktree_containment(repo_root, wt_dir, swarm_id=clean_swarm)

    async with _repo_lock(repo_root):
        if wt_dir.is_dir() and (wt_dir / ".git").exists():
            rc_st, st_out, _ = await _run_git(wt_dir, "status", "--porcelain", timeout=min(10.0, timeout))
            rc_br, br_out, _ = await _run_git(wt_dir, "rev-parse", "--abbrev-ref", "HEAD", timeout=min(10.0, timeout))
            actual_branch = br_out.decode("utf-8", errors="replace").strip() if rc_br == 0 else branch
            if rc_st == 0 and not st_out.decode("utf-8", errors="replace").strip():
                return WorktreeInfo(
                    repo_root=str(repo_root),
                    worktree_path=str(wt_dir),
                    branch=actual_branch or branch,
                    created=False,
                    swarm_id=clean_swarm,
                )
            rc_rs, _, err_rs = await _run_git(wt_dir, "reset", "--hard", safe_ref, timeout=min(15.0, timeout))
            if rc_rs != 0:
                err_txt = err_rs.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"Failed to reset dirty worktree at {wt_dir}: {err_txt}")
            rc_cl, _, err_cl = await _run_git(wt_dir, "clean", "-fd", timeout=min(15.0, timeout))
            if rc_cl != 0:
                err_txt = err_cl.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"Failed to clean dirty worktree at {wt_dir}: {err_txt}")
            return WorktreeInfo(
                repo_root=str(repo_root),
                worktree_path=str(wt_dir),
                branch=actual_branch or branch,
                created=False,
                swarm_id=clean_swarm,
            )

        await _run_git(repo_root, "worktree", "prune", timeout=min(15.0, timeout))
        rc, _, err_b = await _run_git(
            repo_root,
            "worktree",
            "add",
            "-B",
            branch,
            "--",
            str(wt_dir),
            safe_ref,
            timeout=timeout,
        )
        if rc != 0:
            err_text = err_b.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Failed to create git worktree at {wt_dir}: {err_text}")

    return WorktreeInfo(
        repo_root=str(repo_root),
        worktree_path=str(wt_dir),
        branch=branch,
        created=True,
        swarm_id=clean_swarm,
    )


async def capture_worktree_summary(
    worktree_path: str | Path | None,
    *,
    timeout: float = 15.0,
) -> dict[str, str]:
    """Capture compact `git status --short` and `git diff --stat HEAD` summaries for a worktree."""
    norm = store.normalize_local_path(str(worktree_path)) if worktree_path else ""
    if not norm or not Path(norm).is_dir():
        return {}
    try:
        (rc_s, out_s, _), (rc_d, out_d, _) = await asyncio.gather(
            _run_git(norm, "status", "--short", timeout=timeout),
            _run_git(norm, "diff", "--stat", "HEAD", "--", timeout=timeout),
        )
        return {
            "status": out_s.decode("utf-8", errors="replace").strip() if rc_s == 0 else "",
            "diffStat": out_d.decode("utf-8", errors="replace").strip() if rc_d == 0 else "",
        }
    except Exception:
        return {}


async def inspect_git_diff(
    target_dir: str | Path | None,
    *,
    include_patch: bool = True,
    max_bytes: int = 200_000,
    branch_hint: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Inspect git status, diff stat, untracked files, and bounded patch in `target_dir`."""
    norm_dir = store.normalize_local_path(str(target_dir)) if target_dir else ""
    if not norm_dir or not Path(norm_dir).is_dir():
        return {
            "ok": False,
            "error": "No valid worktreePath or workdir for inspection.",
            "path": norm_dir or None,
            "branch": branch_hint,
            "status": "",
            "diffStat": "",
            "patch": "",
            "untracked": [],
            "truncated": False,
        }

    try:
        rc_br, out_br, err_br = await _run_git(norm_dir, "rev-parse", "--abbrev-ref", "HEAD", timeout=timeout)
        if rc_br != 0:
            rc_root, _, _ = await _run_git(norm_dir, "rev-parse", "--is-inside-work-tree", timeout=timeout)
            if rc_root != 0:
                return {
                    "ok": False,
                    "error": err_br.decode("utf-8", errors="replace").strip() or "Not a git repository.",
                    "path": norm_dir,
                    "branch": branch_hint,
                    "status": "",
                    "diffStat": "",
                    "patch": "",
                    "untracked": [],
                    "truncated": False,
                }
            has_head = False
            branch_name = branch_hint or "HEAD"
        else:
            has_head = True
            branch_name = out_br.decode("utf-8", errors="replace").strip() or branch_hint

        diff_ref = ("HEAD", "--") if has_head else ("--",)
        coros = [
            _run_git(norm_dir, "status", "--short", "--branch", timeout=timeout),
            _run_git(norm_dir, "diff", "--stat", *diff_ref, timeout=timeout),
            _run_git(norm_dir, "ls-files", "--others", "--exclude-standard", timeout=timeout),
        ]
        if include_patch:
            coros.append(_run_git(norm_dir, "diff", *diff_ref, timeout=timeout))

        results = await asyncio.gather(*coros)
        status_txt = results[0][1].decode("utf-8", errors="replace").strip()
        diff_stat_txt = results[1][1].decode("utf-8", errors="replace").strip()
        untracked_list = [
            ln.strip() for ln in results[2][1].decode("utf-8", errors="replace").splitlines() if ln.strip()
        ]
        patch_txt = ""
        truncated = False
        if include_patch and len(results) > 3:
            raw_patch = results[3][1]
            limit = max(1024, int(max_bytes))
            if len(raw_patch) > limit:
                truncated = True
                raw_patch = raw_patch[:limit]
            patch_txt = raw_patch.decode("utf-8", errors="replace")

        return {
            "ok": True,
            "path": norm_dir,
            "branch": branch_name,
            "status": status_txt,
            "diffStat": diff_stat_txt,
            "patch": patch_txt,
            "untracked": untracked_list,
            "truncated": truncated,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "path": norm_dir,
            "branch": branch_hint,
            "status": "",
            "diffStat": "",
            "patch": "",
            "untracked": [],
            "truncated": False,
        }


async def _rmdir_empty_with_retries(
    target_dir: Path,
    *,
    attempts: int = 8,
    base_delay: float = 0.06,
) -> bool:
    """Safely remove an empty directory only (NEVER calls recursive rmtree)."""
    if not target_dir.exists():
        return True
    for attempt in range(max(1, attempts)):
        if not target_dir.exists():
            return True
        try:
            if target_dir.is_dir():
                os.rmdir(target_dir)
                return True
            return False
        except OSError:
            pass
        if attempt + 1 < attempts:
            await asyncio.sleep(base_delay * (attempt + 1))
    return not target_dir.exists()


_cleanup_leftover_worktree_dir = _rmdir_empty_with_retries


async def remove_worktree(
    workdir: str | Path,
    worktree_path: str | Path,
    *,
    swarm_id: str | None = None,
    branch: str | None = None,
    force: bool = True,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Remove a single swarm-scoped git worktree (strictly contained; NEVER runs rmtree on git failure)."""
    repo_root = await resolve_repo_root(workdir, timeout=min(10.0, timeout))
    wt_path, swarm_wt_root, clean_swarm = _verify_worktree_containment(
        repo_root, worktree_path, swarm_id=swarm_id,
    )
    wt_norm = str(wt_path)
    safe_branch = _validate_branch_name(branch) if branch else None

    await win_launcher.find_and_kill_orphan_worker_processes(
        swarm_id=clean_swarm,
        worker_name=wt_path.name,
        worktree_path=wt_norm,
    )

    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.extend(["--", wt_norm])

    async with _repo_lock(repo_root):
        rc, _, err_b = await _run_git(repo_root, *args, timeout=timeout)
        if rc != 0:
            await asyncio.sleep(0.15)
            await _run_git(repo_root, "worktree", "prune", timeout=min(10.0, timeout))
            rc, _, err_b = await _run_git(repo_root, *args, timeout=timeout)
        if rc == 0:
            await _run_git(repo_root, "worktree", "prune", timeout=min(10.0, timeout))
            # Only clean empty directory remnants AFTER git worktree remove succeeded (never rmtree on failure!)
            await _rmdir_empty_with_retries(wt_path, attempts=8)
            if swarm_wt_root.is_dir():
                await _rmdir_empty_with_retries(swarm_wt_root, attempts=4)
            wt_base = repo_root / ".worktrees"
            if wt_base.is_dir():
                await _rmdir_empty_with_retries(wt_base, attempts=4)

        removed_branch = False
        if rc == 0 and safe_branch:
            rc_br, _, _ = await _run_git(repo_root, "branch", "-D", "--", safe_branch, timeout=min(10.0, timeout))
            removed_branch = rc_br == 0

    return {
        "ok": rc == 0,
        "repoRoot": str(repo_root),
        "swarmId": clean_swarm,
        "worktreePath": wt_norm,
        "branch": safe_branch,
        "removedBranch": removed_branch,
        "error": err_b.decode("utf-8", errors="replace").strip() if rc != 0 else "",
    }


async def prune_worktrees(
    workdir: str | Path,
    *,
    active_ids: set[str] | None = None,
    swarm_id: str | None = None,
    prefix: str = "swarm",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Prune non-active worktrees strictly inside `.worktrees/<swarm_id>/` and `swarm/<swarm_id>/*` branches."""
    norm_wd = store.assert_safe_local_path(workdir)
    if not norm_wd or not Path(norm_wd).is_dir():
        raise ValueError(f"Directory does not exist: {workdir}")

    rc_root, out_root, _ = await _run_git(norm_wd, "rev-parse", "--show-toplevel", timeout=10.0)
    repo_root = Path(store.assert_safe_local_path(out_root.decode("utf-8", errors="replace").strip())) if rc_root == 0 else Path(norm_wd)
    active = {_sanitize_slug(x) for x in (active_ids or ()) if str(x).strip()} | set(active_ids or ())
    clean_swarm = _resolve_swarm_slug(swarm_id)
    clean_prefix = _sanitize_slug(prefix, default="swarm")
    swarm_wt_root = repo_root / ".worktrees" / clean_swarm
    br_prefix = f"{clean_prefix}/{clean_swarm}/"

    async with _repo_lock(repo_root):
        rc_wt, out_wt, _ = await _run_git(repo_root, "worktree", "list", "--porcelain", timeout=timeout)
        removed_wt: list[str] = []
        if rc_wt == 0:
            for line in out_wt.decode("utf-8", errors="replace").splitlines():
                if not line.startswith("worktree "):
                    continue
                wt_p = line.split("worktree ", 1)[1].strip()
                if not store.is_path_within(wt_p, [swarm_wt_root]):
                    continue
                wt_path_obj = Path(store.assert_safe_local_path(wt_p))
                if os.path.normcase(os.path.realpath(wt_path_obj)) == os.path.normcase(os.path.realpath(swarm_wt_root)):
                    continue
                ident = wt_path_obj.name
                if ident not in active:
                    await win_launcher.find_and_kill_orphan_worker_processes(
                        swarm_id=clean_swarm,
                        worker_name=ident,
                        worktree_path=str(wt_path_obj),
                    )
                    rc_rm, _, _ = await _run_git(
                        repo_root, "worktree", "remove", "--force", "--", str(wt_path_obj), timeout=timeout,
                    )
                    if rc_rm != 0:
                        await asyncio.sleep(0.15)
                        rc_rm, _, _ = await _run_git(
                            repo_root, "worktree", "remove", "--force", "--", str(wt_path_obj), timeout=timeout,
                        )
                    if rc_rm == 0:
                        removed_wt.append(str(wt_path_obj))
                        await _rmdir_empty_with_retries(wt_path_obj, attempts=6)

        rc_prune, _, _ = await _run_git(repo_root, "worktree", "prune", timeout=timeout)

        leftover_dirs: list[str] = []
        if swarm_wt_root.is_dir():
            try:
                entries = list(swarm_wt_root.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                if not entry.is_dir() or not store.is_path_within(entry, [swarm_wt_root]):
                    continue
                if entry.name not in active:
                    await win_launcher.find_and_kill_orphan_worker_processes(
                        swarm_id=clean_swarm,
                        worker_name=entry.name,
                        worktree_path=str(entry),
                    )
                    cleaned = await _rmdir_empty_with_retries(entry, attempts=6)
                    if not cleaned and entry.exists():
                        leftover_dirs.append(str(entry))
            await _rmdir_empty_with_retries(swarm_wt_root, attempts=6)

        wt_base = repo_root / ".worktrees"
        if wt_base.is_dir():
            try:
                if not any(wt_base.iterdir()):
                    await _rmdir_empty_with_retries(wt_base, attempts=6)
            except OSError:
                pass

        rc_refs, out_refs, _ = await _run_git(
            repo_root,
            "for-each-ref",
            "--format=%(refname:short)",
            f"refs/heads/{br_prefix}",
            timeout=timeout,
        )
        removed_branches: list[str] = []
        if rc_refs == 0:
            for ref in out_refs.decode("utf-8", errors="replace").splitlines():
                br = ref.strip()
                if not br.startswith(br_prefix):
                    continue
                ident = br[len(br_prefix):]
                if ident not in active:
                    try:
                        safe_br = _validate_branch_name(br)
                    except ValueError:
                        continue
                    rc_del, _, _ = await _run_git(repo_root, "branch", "-D", "--", safe_br, timeout=15.0)
                    if rc_del == 0:
                        removed_branches.append(safe_br)

    return {
        "ok": True,
        "repoRoot": str(repo_root),
        "swarmId": clean_swarm,
        "removed": removed_wt,
        "removedBranches": removed_branches,
        "leftoverDirs": leftover_dirs,
        "pruned": rc_prune == 0,
    }
