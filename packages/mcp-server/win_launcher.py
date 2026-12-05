"""Minimal subprocess fallback launcher, strict env allowlist, Win32 Job Object tree-kill, and worker preamble."""

from __future__ import annotations

import asyncio, ctypes, json, os, re, runpy, signal, socket, subprocess, sys, threading
from ctypes import wintypes
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path: sys.path.insert(0, _HERE)
import board as board_mod, models

_ALLOWED_ENV = frozenset({"PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS", "OS", "LANG", "TERM", "COLORTERM", "SHELL", "USER", "USERNAME", "SSH_AUTH_SOCK", "VIRTUAL_ENV", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "PYTHONUTF8", "PYTHONIOENCODING", "HERMES_HOME", "HERMES_PROFILE", "HERMES_YOLO_MODE", "HERMES_INFERENCE_PROVIDER", "HERMES_EPHEMERAL_SYSTEM_PROMPT", "HERMES_PREFILL_MESSAGES_FILE", "HERMES_ENABLE_PROJECT_PLUGINS"})
_BLOCKED_KEYS, _BLOCKED_PREFIXES = frozenset({"HERMES_A2A_HTTP_TOKEN", "HERMES_SWARM_HTTP_TOKEN"}), ("ANTIGRAVITY_", "MCP_")
_SECRET_SUBS, _K32, _JOB_LOCK, _PID_JOBS = ("SECRET", "PASSWORD", "PASSWD", "API_KEY", "APIKEY", "AUTH_TOKEN", "ACCESS_TOKEN"), None, threading.Lock(), {}


def _install_safe_socketpair(timeout_s: float = 10.0) -> None:
    if sys.platform != "win32": return
    def _safe_socketpair(family: int | None = None, type: int = socket.SOCK_STREAM, proto: int = 0):
        af_u = getattr(socket, "AF_UNIX", None)
        if family is None or (af_u is not None and family == af_u): family = socket.AF_INET
        if family not in (socket.AF_INET, socket.AF_INET6) or type != socket.SOCK_STREAM or proto != 0: raise ValueError("Unsupported socketpair")
        ls = socket.socket(family, type, proto)
        try:
            ls.bind(("127.0.0.1" if family == socket.AF_INET else "::1", 0)); ls.listen(1); addr, port = ls.getsockname()[:2]
            cs = socket.socket(family, type, proto)
            try: cs.settimeout(timeout_s); cs.connect((addr, port)); cs.settimeout(None); ls.settimeout(timeout_s); ss, _ = ls.accept()
            except BaseException: cs.close(); raise
        finally: ls.close()
        if ss.getsockname() != cs.getpeername() or cs.getsockname() != ss.getpeername(): ss.close(); cs.close(); raise ConnectionError("Peer mismatch")
        ss.setblocking(True); cs.setblocking(True); return ss, cs
    socket.socketpair = _safe_socketpair
    if hasattr(socket, "_fallback_socketpair"): socket._fallback_socketpair = _safe_socketpair


def build_worker_subprocess_env(base_env: dict[str, str] | None = None, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: str(v) for k, v in (base_env if base_env is not None else os.environ).items() for ku in [k.upper()] if ku not in _BLOCKED_KEYS and not any(ku.startswith(p) for p in _BLOCKED_PREFIXES) and (ku in _ALLOWED_ENV or ku.startswith("LC_") or (ku.startswith("GIT_") and "ASKPASS" not in ku and "CREDENTIAL" not in ku)) and not any(s in ku for s in _SECRET_SUBS)}
    env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "HERMES_A2A_NO_AUTO_HTTP": "1"})
    for k, v in (extra or {}).items():
        if v is not None and k.upper() not in _BLOCKED_KEYS and not any(k.upper().startswith(p) for p in _BLOCKED_PREFIXES): env[k] = str(v)
    return env


def build_worker_preamble(cfg: models.WorkerConfig, *, swarm_id: str, task_id: str, context_id: str, board_dir: Path, http_url: str | None = None, token_file: Path | None = None, conversation_id: str | None = None) -> str:
    _ = (task_id, context_id, http_url, token_file, conversation_id)
    role, name = models.validate_worker_role(cfg.role), cfg.worker_name or f"{cfg.role}-worker"
    ch = ", ".join(board_mod.channel_display_name(c) for c in (cfg.channels or [models.DEFAULT_CHANNEL]))
    parent = f" | Forked: @{cfg.fork_from}" if cfg.fork_from else ""
    if role == "narrator":
        return f"[SWARM NARRATOR @{name} | swarm={swarm_id} | dir={board_dir.as_posix()}]\n- Read-only observer: never edit files, run tests, or call `swarm_post`.\n- Use `swarm_read(since=0)` and `swarm_wait(since=<LAST_SEQ>, mentions_only=false)` to maintain summaries citing `#seq`."
    if role == "monitor":
        return f"[SWARM MONITOR @{name} | swarm={swarm_id}]\n- Never edit/build. Park via `swarm_wait(since=<LAST_SEQ>, mentions_only=true)`.\n- Post via `swarm_post` ONLY to break a genuine stall (`@coordinator` or one stalled peer; never `@all`/`@primary`)."
    hint = {"worker": "Own your assigned slice; delegate focused leaf discovery/tests via synchronous `delegate_task`.", "verifier": "Verify claims against real files, diffs, and bounded command runs; report PASS/FAIL with exact counts.", "researcher": "Investigate thoroughly and return cited file/line/doc findings."}.get(role, "Execute and verify your assigned task cleanly.")
    return (
        f"[SWARM {role.upper()} @{name} | swarm={swarm_id} | channels={ch}{parent}]\n- {hint}\n"
        "- Live on the Swarm Board: call `swarm_read(since=0)` at start to absorb peer context/specs, and use native `swarm_post`, `swarm_read`, `swarm_claim`, `swarm_release`, `swarm_status`, `swarm_wait` directly (never wrap in batched `tool_call` JSON; never send `Probe post`).\n"
        "- Engineering Slack/Jira Discipline: post concise `[progress]`, findings, warnings, or unexpected regressions/anomalies openly (`swarm_post`). Whenever you hit an unexpected regression, subtle bug, or need design guidance, mention `@<specialist>`, `@<peer>`, or `@coordinator` to ask or share tips directly; skip empty thanks/ack echoes.\n"
        "- Finish Cleanly: post final results with `@coordinator [done] ...` (or hand off to `@<peer>`) and `swarm_release` scopes before finishing; if blocked on `@coordinator`, post a `question`/`escalation` and end with `[INPUT_REQUIRED]`."
    )


def resolve_hermes_win_runtime(hermes_home: Path | None = None) -> tuple[Path, Path] | None:
    if sys.platform != "win32": return None
    hh = hermes_home or (Path(os.environ["HERMES_HOME"].strip()) if os.environ.get("HERMES_HOME", "").strip() else Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "hermes")
    adir = hh / "hermes-agent"
    if not (adir / "hermes_cli" / "main.py").is_file(): return None
    py: Path | None = None
    if (hh / "bin" / "hermes.cmd").is_file():
        try:
            m = re.search(r'"([^"]*python\.exe)"', (hh / "bin" / "hermes.cmd").read_text(encoding="utf-8", errors="replace"), re.I)
            if m and Path(m.group(1)).is_file(): py = Path(m.group(1))
        except OSError: pass
    if py is None and (hh / "tools").is_dir():
        cands = sorted((hh / "tools").glob("python-*/python.exe")); py = cands[-1] if cands else None
    return (py, adir) if (py and py.is_file()) else None


def build_hermes_worker_argv(hermes_args: list[str], *, hermes_home: Path | None = None, hermes_exe: Path | None = None, launcher_script: Path | None = None) -> list[str]:
    lch = launcher_script or Path(__file__).resolve(); wrt = resolve_hermes_win_runtime(hermes_home) if lch.is_file() else None
    return [str(wrt[0]), "-I", str(lch), "--hermes-agent-dir", str(wrt[1]), "--", *hermes_args] if wrt else [str(hermes_exe) if hermes_exe else "hermes", *hermes_args]


def hidden_subprocess_kwargs(*, new_process_group: bool = True) -> dict[str, Any]:
    if sys.platform == "win32": return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) if new_process_group else 0)}
    return {"start_new_session": True} if new_process_group else {}


def _win32_job_op(pid: int, *, attach: bool = False, terminate: bool = True) -> int | bool | None:
    global _K32
    if sys.platform != "win32" or pid <= 0: return None if attach else False
    if _K32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        for fn, a, r in (("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE), ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL), ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL), ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL), ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE), ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL)):
            getattr(k, fn).argtypes, getattr(k, fn).restype = a, r
        _K32 = k
    if not attach:
        with _JOB_LOCK: job = _PID_JOBS.pop(pid, None)
        if not job: return False
        try:
            if terminate: _K32.TerminateJobObject(job, 1)
        except Exception: pass
        finally:
            try: _K32.CloseHandle(job)
            except Exception: pass
        return True
    class _B(ctypes.Structure): _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]
    class _E(ctypes.Structure): _fields_ = [("BasicLimitInformation", _B), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
    job = _K32.CreateJobObjectW(None, None)
    if not job: return None
    ext = _E(); ext.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _K32.SetInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext)) or not (ph := _K32.OpenProcess(0x0101, False, int(pid))):
        _K32.CloseHandle(job); return None
    try:
        if not _K32.AssignProcessToJobObject(job, ph): _K32.CloseHandle(job); return None
    finally: _K32.CloseHandle(ph)
    with _JOB_LOCK: _PID_JOBS[pid] = int(job)
    return int(job)


async def spawn_hermes_subprocess(cmd: list[str], *, cwd: str | None = None, env: dict[str, str] | None = None, stream_limit: int = 8 * 1024 * 1024, hidden: bool = True, new_process_group: bool = True) -> asyncio.subprocess.Process:
    kw = hidden_subprocess_kwargs(new_process_group=new_process_group) if hidden else ({"start_new_session": True} if new_process_group and sys.platform != "win32" else {})
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd or None, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=stream_limit, env=env, **kw)
    if sys.platform == "win32" and proc.pid: _win32_job_op(proc.pid, attach=True)
    return proc
def kill_process_tree_sync(pid: int, *, timeout: float = 3.0) -> None:
    if not isinstance(pid, int) or pid <= 0: return
    try:
        if sys.platform == "win32":
            _win32_job_op(pid, terminate=True)
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False, **hidden_subprocess_kwargs(new_process_group=False))
        else:
            try: os.killpg(os.getpgid(pid), signal.SIGKILL)
            except OSError: os.kill(pid, signal.SIGKILL)
    except Exception: pass
async def kill_process_tree(proc_or_pid: asyncio.subprocess.Process | int, *, timeout: float = 5.0) -> None:
    proc = None if isinstance(proc_or_pid, int) else proc_or_pid
    pid = proc_or_pid if isinstance(proc_or_pid, int) else (proc.pid if proc else 0)
    if proc is not None and proc.returncode is not None:
        if pid: _win32_job_op(pid, terminate=False)
        return
    if not pid or pid <= 0: return
    try:
        if sys.platform == "win32":
            _win32_job_op(pid, terminate=True)
            k = await asyncio.create_subprocess_exec("taskkill", "/PID", str(pid), "/T", "/F", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **hidden_subprocess_kwargs(new_process_group=False))
            try: await asyncio.wait_for(k.wait(), timeout=timeout)
            except (asyncio.TimeoutError, TimeoutError): k.kill(); await k.wait()
            if proc is not None and proc.returncode is None:
                try: proc.kill(); await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception: pass
        else:
            for sig, ws in ((signal.SIGTERM, min(2.0, timeout)), (signal.SIGKILL, 2.0)):
                try: os.killpg(os.getpgid(pid), sig)
                except OSError:
                    if proc is not None: (proc.terminate if sig == signal.SIGTERM else proc.kill)()
                if proc is not None:
                    try: await asyncio.wait_for(proc.wait(), timeout=ws); return
                    except (asyncio.TimeoutError, TimeoutError): pass
    except Exception:
        if proc is not None:
            try: proc.kill()
            except Exception: pass
def _is_protected_process(pid: int, name: str, cmdline: str, protected: set[int]) -> bool:
    if pid <= 0 or pid in protected: return True
    ex, cs = str(name or "").strip().lower(), str(cmdline or "").replace("\\", "/").lower()
    return any(t in ex or t in cs for t in ("antigravity", "language_server", "hermes-gateway", "get-ciminstance win32_process", "hermes_cli/gateway", "hermes_cli.gateway")) or bool(re.search(r"\bhermes(?:\.exe)?\s+gateway\b", cs)) or (("node" in ex or bool(re.search(r"(?:^|/|\s)node(?:\.exe)?(?:\s|$|\"|')", cs))) and any(t in cs for t in ("sidecar", "wakeup_bridge", "swarm_board", "main.mjs", "hermes-swarm", "mcp-servers"))) or (any(t in cs for t in ("hermes-a2a-mcp", "mcp-server", "hermes-swarm")) and "server.py" in cs)
async def _list_process_rows(timeout: float = 4.0) -> list[dict[str, Any]]:
    if sys.platform == "win32":
        ps = "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.CommandLine -like '*board_cli*' -or $_.CommandLine -like '*.worktrees*' -or $_.CommandLine -like '*prompt-task-*' -or $_.CommandLine -like '*win_launcher*') } | Select-Object Name,ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec("powershell", "-NoProfile", "-NonInteractive", "-Command", ps, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, **hidden_subprocess_kwargs(new_process_group=False))
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            p = json.loads(out_b.decode("utf-8", errors="replace").strip() or "[]")
            items = p if isinstance(p, list) else ([p] if isinstance(p, dict) else [])
            return [{"pid": int(i.get("ProcessId") or 0), "ppid": int(i.get("ParentProcessId") or 0), "name": str(i.get("Name") or ""), "cmdline": str(i.get("CommandLine") or ""), "cwd": ""} for i in items if isinstance(i, dict) and i.get("ProcessId")]
        except Exception:
            if proc is not None and proc.returncode is None: await kill_process_tree(proc, timeout=1.0)
            return []
    rows = []
    for e in (Path("/proc").iterdir() if Path("/proc").is_dir() else ()):
        if e.name.isdigit():
            try:
                cmd = (e / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
                if any(k in cmd for k in ("board_cli", ".worktrees", "prompt-task-")): rows.append({"pid": int(e.name), "ppid": 0, "name": (e / "comm").read_text(errors="replace").strip(), "cmdline": cmd, "cwd": os.readlink(e / "cwd") if (e / "cwd").exists() else ""})
            except OSError: pass
    return rows
async def find_and_kill_orphan_worker_processes(*, swarm_id: str, worker_name: str, worktree_path: str | None = None, task_ids: list[str] | None = None, timeout: float = 4.0) -> list[int]:
    sid, wname, tids = str(swarm_id or "").strip(), str(worker_name or "").strip(), [str(t or "").strip().lower() for t in (task_ids or ()) if str(t or "").strip()]
    if not (sid or wname or worktree_path or tids) or not (rows := await _list_process_rows(timeout=timeout)): return []
    ppids, prot, cur = {int(r.get("pid") or 0): int(r.get("ppid") or 0) for r in rows if int(r.get("pid") or 0) > 0}, {os.getpid()}, os.getpid()
    for _ in range(32):
        if not (p := ppids.get(cur)) or p in prot: break
        prot.add(p); cur = p
    nwt = str(worktree_path or "").replace("\\", "/").rstrip("/").lower()
    nwt = nwt if len(nwt) > 3 and Path(nwt).name not in ("", ".", "..") else ""
    w_re = re.compile(rf"/\.worktrees/(?:[^/]+/|a2a-)?{re.escape(wname.lower())}(?=$|[/\s\"';|&),])", re.I) if wname else None
    wt_re = re.compile(rf"{re.escape(nwt)}(?=$|[/\s\"';|&),])", re.I) if nwt else None
    matched = [int(r.get("pid") or 0) for r in rows for cmd, cwd in [(str(r.get("cmdline") or ""), str(r.get("cwd") or ""))] for cs, cwds in [(cmd.replace("\\", "/").lower(), cwd.replace("\\", "/").lower())] if not _is_protected_process(int(r.get("pid") or 0), str(r.get("name") or ""), cmd, prot) and (any(f"prompt-{t if t.startswith('task-') else 'task-' + t}" in cs for t in tids) or ("board_cli" in cs and wname and re.search(rf"(?:--agent|--sender)(?:\s*=|\s+)[\"']?{re.escape(wname)}[\"']?(?=$|[\s\"';|&),])", cmd, re.I) and ((not sid) or (sid.lower() in cs))) or (nwt and ((wt_re and wt_re.search(cs)) or cwds == nwt or cwds.startswith(nwt + "/"))) or (w_re and (w_re.search(cs) or (cwds and w_re.search(cwds)))))]
    if matched: await asyncio.gather(*(kill_process_tree(p, timeout=timeout) for p in matched), return_exceptions=True)
    return matched
def main() -> None:
    argv, adir = list(sys.argv[1:]), ""
    if len(argv) >= 2 and argv[0] == "--hermes-agent-dir": adir, argv = argv[1], argv[2:]
    if argv and argv[0] == "--": argv = argv[1:]
    _install_safe_socketpair()
    for k in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"): os.environ.pop(k, None)
    if adir and Path(adir).is_dir(): sys.path.insert(0, adir)
    sys._hermes_pin_default_home = True  # type: ignore[attr-defined]
    import hermes_bootstrap  # noqa: F401
    from hermes_constants import get_default_hermes_root
    os.environ.setdefault("HERMES_HOME", str(get_default_hermes_root()))
    sys.argv = ["hermes", *argv]; runpy.run_module("hermes_cli.main", run_name="__main__", alter_sys=True)
if __name__ == "__main__": main()
