#!/usr/bin/env python3
"""Agent Sessions board: which Grok, Codex, and Agy session is open, where, and what it is about.

Reads ~/.grok, ~/.codex, and ~/.gemini/antigravity-cli on this machine.
Optionally collects an SSH peer configured through AGENT_SESSIONS_PEER_*
environment variables. Runs locally by default and binds to 127.0.0.1 only.

    python3 server.py --port 8791 --no-open
    python3 server.py --dump
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

GROK_HOME = Path(os.environ.get("GROK_HOME", Path.home() / ".grok"))
CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
AGY_HOME = Path(os.environ.get("AGY_HOME", Path.home() / ".gemini" / "antigravity-cli"))
SESSIONS = GROK_HOME / "sessions"
ACTIVE = GROK_HOME / "active_sessions.json"
THIS_HOST = os.uname().nodename
PREFERRED_PORT = 8791
CLIS = ("grok", "codex", "agy")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

TERMINALS = {
    "alacritty",
    "kitty",
    "wezterm",
    "wezterm-gui",
    "foot",
    "footclient",
    "konsole",
    "xterm",
    "urxvt",
    "st",
    "ghostty",
    "tilix",
    "terminator",
    "gnome-terminal",
    "gnome-terminal-server",
    "kgx",
    "blackbox",
}

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}
_SEARCH_LOCK = threading.Lock()
_SEARCH_STATE = {
    "stamp": None,
    "texts": {},
    "peer_rev": "",
    "peer_stamp": "",
    "peer_texts": {},
    "peer_fail_until": 0.0,
}


def proc_text(pid: int, name: str) -> str:
    try:
        return Path(f"/proc/{pid}/{name}").read_text().strip()
    except OSError:
        return ""


def proc_comm(pid: int) -> str:
    return proc_text(pid, "comm")


def proc_ppid(pid: int) -> int:
    status = proc_text(pid, "status")
    for line in status.splitlines():
        if line.startswith("PPid:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return 0
    return 0


def proc_env(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        try:
            out[key.decode()] = value.decode(errors="replace")
        except UnicodeDecodeError:
            continue
    return out


def tty_of(pid: int) -> str:
    try:
        dest = os.readlink(f"/proc/{pid}/fd/0")
    except OSError:
        return ""
    if dest.startswith("/dev/"):
        return dest[len("/dev/") :]
    return ""


def is_grok(pid: int) -> bool:
    comm = proc_comm(pid)
    return comm == "grok" or comm.startswith("grok-")


def where(pid: int) -> dict:
    env = proc_env(pid)
    app = ""
    cur = pid
    for _ in range(10):
        comm = proc_comm(cur)
        if comm in TERMINALS or comm.startswith("gnome-terminal"):
            app = "gnome-terminal" if comm.startswith("gnome-terminal") else comm
            break
        parent = proc_ppid(cur)
        if parent <= 1 or parent == cur:
            break
        cur = parent
    return {
        "tty": tty_of(pid),
        "terminal": app,
        "tmux": "TMUX" in env or "TMUX_PANE" in env,
        "zellij": "ZELLIJ" in env,
        "ssh": "SSH_CONNECTION" in env or "SSH_TTY" in env,
    }


def squash(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def load_active() -> list:
    data = load_json(ACTIVE)
    if isinstance(data, dict):
        data = data.get("sessions") or data.get("active") or []
    return data if isinstance(data, list) else []


def load_summaries() -> dict[str, dict]:
    found: dict[str, dict] = {}
    if not SESSIONS.is_dir():
        return found
    for summary_path in SESSIONS.glob("*/*/summary.json"):
        data = load_json(summary_path)
        if not isinstance(data, dict):
            continue
        info = data.get("info") or {}
        sid = info.get("id") or summary_path.parent.name
        data["_dir"] = str(summary_path.parent)
        found[sid] = data
    return found


_USER_ASK_CACHE: dict[str, tuple[int, int, str]] = {}


def last_user_message(updates: Path, limit: int = 280) -> str:
    """Last thing the user typed in this chat.

    The ask is often near the start of updates.jsonl, with tool output after it.
    Reading only the tail misses it. The scan is cached on size and mtime so the
    board can refresh without rereading every chat.
    """
    try:
        st = updates.stat()
    except OSError:
        return ""
    key = str(updates)
    cached = _USER_ASK_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    text = squash(_last_user_text(updates), limit)
    if len(_USER_ASK_CACHE) > 500:
        _USER_ASK_CACHE.clear()
    _USER_ASK_CACHE[key] = (st.st_mtime_ns, st.st_size, text)
    return text


def _last_user_text(updates: Path) -> str:
    chunks: list[tuple[object, str]] = []
    try:
        with updates.open("rb") as handle:
            for raw in handle:
                if b"user_message_chunk" not in raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                update = (obj.get("params") or {}).get("update") or {}
                if update.get("sessionUpdate") != "user_message_chunk":
                    continue
                content = update.get("content") or {}
                text = content.get("text") or ""
                if not isinstance(text, str) or not text.strip():
                    continue
                meta = content.get("_meta") or {}
                chunks.append((meta.get("promptIndex"), text))
    except OSError:
        return ""
    if not chunks:
        return ""
    last_idx = chunks[-1][0]
    if last_idx is None:
        return chunks[-1][1]
    return "".join(text for idx, text in chunks if idx == last_idx)


def grok_you_asked(summary: dict) -> str:
    session_dir = summary.get("_dir")
    if not session_dir:
        return ""
    return last_user_message(Path(session_dir) / "updates.jsonl")


SID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def session_path(sid: str) -> Path:
    if not SID_RE.fullmatch(sid or ""):
        raise ValueError("unknown session")
    raw = (load_summaries().get(sid) or {}).get("_dir")
    if not raw:
        raise ValueError("unknown session")
    path = Path(raw).resolve()
    root = SESSIONS.resolve()
    if path.parent.parent != root or path.name != sid or not path.is_dir():
        raise ValueError("unknown session")
    return path


def session_is_alive(sid: str) -> bool:
    for entry in load_active():
        if not isinstance(entry, dict) or entry.get("session_id") != sid:
            continue
        try:
            pid = int(entry.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid and is_grok(pid):
            return True
        break
    return process_holds_session(sid)


def process_holds_session(sid: str) -> bool:
    """True when a live process other than this one has a file open inside the session directory."""
    root = str(session_path(sid))
    prefix = root if root.endswith(os.sep) else root + os.sep
    proc = Path("/proc")
    if not proc.is_dir():
        return False
    me = os.getpid()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        for dest in proc_fds(pid):
            if dest == root or dest.startswith(prefix):
                return True
    return False


def retitle_index(sid: str, title: str) -> None:
    db = SESSIONS / "session_search.sqlite"
    if not db.exists():
        return
    try:
        con = sqlite3.connect(db, timeout=2)
    except sqlite3.Error:
        return
    try:
        con.execute("UPDATE session_docs SET title = ? WHERE session_id = ?", (title, sid))
        con.commit()
    except sqlite3.Error:
        con.rollback()
    finally:
        con.close()


def rename_session(sid: str, title: str) -> None:
    title = " ".join((title or "").split())
    if not title or len(title) > 80:
        raise ValueError("use a title of 1 to 80 characters")
    path = session_path(sid) / "summary.json"
    data = load_json(path)
    if not isinstance(data, dict):
        raise ValueError("session summary is unreadable")
    data["generated_title"] = title
    data["session_summary"] = title
    data["title_is_manual"] = True
    tmp = path.with_name("summary.json.agent-sessions-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    retitle_index(sid, title)


def grok_bin() -> str:
    # SSH from a peer runs this file with the system PATH, which does not
    # include ~/.grok/bin. A bare "grok" then raises FileNotFoundError and the
    # session directory is left in place.
    candidates = (
        Path.home() / ".grok/bin/grok",
        GROK_HOME / "bin" / "grok",
        Path.home() / ".local/bin/grok",
    )
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return key
    found = shutil.which("grok")
    if found:
        return found
    raise ValueError("grok is not installed on this machine")


def _contained(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def purge_grok_leftovers(sid: str) -> None:
    """Remove search, prompt-history, and memory files for a session already gone.

    ~/.grok/logs/unified.jsonl is shared and still live, so this never rewrites it.
    """
    if not SID_RE.fullmatch(sid or ""):
        raise ValueError("unknown session")
    db = SESSIONS / "session_search.sqlite"
    if db.is_file():
        try:
            con = sqlite3.connect(db, timeout=2)
        except sqlite3.Error:
            con = None
        if con is not None:
            try:
                con.execute("DELETE FROM session_docs WHERE session_id = ?", (sid,))
                con.commit()
            except sqlite3.Error:
                con.rollback()
                raise
            finally:
                con.close()
            with _SEARCH_LOCK:
                _SEARCH_STATE["stamp"] = None
    if SESSIONS.is_dir():
        for history in SESSIONS.glob("*/prompt_history.jsonl"):
            if not _contained(history, SESSIONS):
                continue
            _drop_prompt_history_line(history, sid)
    memory = GROK_HOME / "memory-v2"
    if memory.is_dir():
        prefix = sid + "__"
        for path in memory.rglob(prefix + "*"):
            if not path.is_file() or not path.name.startswith(prefix):
                continue
            if not _contained(path, memory):
                continue
            path.unlink()
    tmp_root = Path("/tmp/sessions")
    tmp_dir = tmp_root / sid
    if _contained(tmp_dir, tmp_root) and tmp_dir.is_dir():
        try:
            next(tmp_dir.iterdir())
        except StopIteration:
            tmp_dir.rmdir()
        except OSError:
            return


def _drop_prompt_history_line(path: Path, sid: str) -> None:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return
    kept: list[str] = []
    changed = False
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        if isinstance(obj, dict) and obj.get("session_id") == sid:
            changed = True
            continue
        kept.append(line)
    if not changed:
        return
    tmp = path.with_name(path.name + ".agent-sessions-tmp")
    try:
        tmp.write_text(("\n".join(kept) + "\n") if kept else "")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def delete_session(sid: str) -> None:
    path = session_path(sid)
    if session_is_alive(sid):
        raise ValueError("that session is still open; quit it in its terminal first")
    completed = subprocess.run(
        [grok_bin(), "sessions", "delete", sid],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
    )
    # A failed CLI delete must leave the directory. Removing it here would
    # leave session_search.sqlite pointing at a chat that is gone.
    if completed.returncode != 0 and path.exists():
        err = (completed.stderr or completed.stdout or "delete failed").strip().splitlines()
        raise ValueError(err[-1][:160] if err else "delete failed")
    if path.exists():
        shutil.rmtree(path)
    if path.exists():
        raise ValueError("could not delete that session")
    purge_grok_leftovers(sid)


def title_of(summary: dict) -> str:
    return (summary.get("generated_title") or summary.get("session_summary") or "").strip()


def resume_cmd(cwd: str, sid: str, cli: str = "grok") -> str:
    if cli == "codex":
        command = f"codex resume {shlex.quote(sid)}"
    elif cli == "agy":
        command = f"agy --conversation {shlex.quote(sid)}"
    else:
        command = f"grok --resume {shlex.quote(sid)}"
    if cwd:
        return f"cd {shlex.quote(cwd)} && {command}"
    return command


def row_from_summary(sid: str, summary: dict, cwd: str) -> dict:
    info = summary.get("info") or {}
    cwd = cwd or info.get("cwd") or ""
    recap = summary.get("last_recap") or ""
    if not isinstance(recap, str):
        recap = ""
    last_turn = summary.get("last_turn_summary") or ""
    if not isinstance(last_turn, str):
        last_turn = ""
    return {
        "id": sid,
        "title": title_of(summary),
        "cwd": cwd,
        "model": summary.get("current_model_id") or "",
        "effort": summary.get("reasoning_effort") or "",
        "messages": summary.get("num_messages") or 0,
        "stats": f"{summary.get('num_messages')} msgs" if summary.get("num_messages") else "",
        "cli": "grok",
        "note": "",
        "updated_at": summary.get("updated_at") or summary.get("last_active_at") or "",
        "last_turn": squash(last_turn, 220),
        "recap": squash(recap, 700),
        "resume": resume_cmd(cwd, sid),
    }


def tag_host(payload: dict, host: str) -> dict:
    for key in ("open", "recent"):
        rows = payload.get(key) or []
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict):
                row["host"] = host
                row["local"] = host == THIS_HOST
    return payload


def peer_ssh() -> tuple[str, list[str]] | None:
    dest = os.environ.get("AGENT_SESSIONS_PEER_DEST", "").strip()
    if not dest:
        return None
    host = dest.rsplit("@", 1)[-1]
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    else:
        host = host.split(":", 1)[0]
    name = os.environ.get("AGENT_SESSIONS_PEER_NAME", "").strip() or host
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6"]
    if "AGENT_SESSIONS_PEER_KEY" in os.environ:
        key = Path(os.environ["AGENT_SESSIONS_PEER_KEY"]).expanduser()
        if not key.is_file():
            return None
        ssh.extend(["-i", str(key), "-o", "IdentitiesOnly=yes"])
    return name, [*ssh, dest]


def config_path() -> Path:
    override = os.environ.get("AGENT_SESSIONS_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "agent-sessions" / "config.json"


def consolidate_label(pattern: str) -> str:
    literal = pattern
    for mark in "*?[":
        literal = literal.split(mark, 1)[0]
    return literal.rstrip("/") or pattern


def parse_consolidate(data: object) -> list[tuple[str, str]]:
    if not isinstance(data, dict) or "consolidate" not in data:
        return []
    raw = data.get("consolidate")
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError("consolidate must be a list of path globs")
    rules: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("consolidate entries must be strings")
        pattern = " ".join(item.split())
        if not pattern or len(pattern) > 240:
            raise ValueError("consolidate pattern is empty or too long")
        label = consolidate_label(pattern)
        if not label.startswith("/") or len(label) < 2:
            raise ValueError("consolidate pattern needs an absolute prefix")
        rules.append((pattern, label))
    return rules


def load_consolidate_rules() -> tuple[list[tuple[str, str]], str]:
    path = config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], ""
    except OSError as exc:
        return [], f"Config: {exc.strerror or 'unreadable'}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return [], "Config: invalid JSON"
    try:
        return parse_consolidate(data), ""
    except ValueError as exc:
        return [], f"Config: {exc}"


def rule_matches(cwd: str, pattern: str) -> bool:
    if not cwd or cwd == ".":
        return False
    path = os.path.normpath(cwd)
    if any(mark in pattern for mark in "*?["):
        return fnmatch.fnmatchcase(path, pattern)
    root = os.path.normpath(pattern)
    if root in ("", "."):
        return False
    return path == root or path.startswith(root + os.sep)


def apply_consolidate(payload: dict) -> str:
    """Group matching working directories. cwd and resume stay on the real path."""
    rules, error = load_consolidate_rules()
    if not rules:
        return error
    for key in ("open", "recent"):
        for row in payload.get(key) or []:
            if not isinstance(row, dict):
                continue
            label = ""
            cwd = str(row.get("cwd") or "")
            for pattern, name in rules:
                if rule_matches(cwd, pattern):
                    label = name
                    break
            if label:
                row["group"] = label
            else:
                row.pop("group", None)
    return error


def peer_script() -> str:
    return os.environ.get("AGENT_SESSIONS_PEER_SCRIPT", "~/agent-sessions/server.py")


def remote_script_cmd(args: list[str]) -> str:
    script = peer_script()
    path = '"$HOME/"' + shlex.quote(script[2:]) if script.startswith("~/") else shlex.quote(script)
    tail = " ".join(shlex.quote(arg) for arg in args)
    inner = f"exec python3 {path} {tail}"
    return f"sh -c {shlex.quote(inner)}"


def fetch_peer() -> tuple[str | None, dict | None, str | None]:
    peer = peer_ssh()
    if peer is None:
        return None, None, None
    name, ssh = peer
    try:
        completed = subprocess.run(
            [*ssh, remote_script_cmd(["--dump", "--no-peer"])],
            capture_output=True,
            text=True,
            timeout=12,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return name, None, f"{name} unreachable ({type(exc).__name__})"
    if completed.returncode != 0:
        err = (completed.stderr or completed.stdout or "peer dump failed").strip().splitlines()
        return name, None, f"{name}: {err[-1][:160] if err else 'peer dump failed'}"
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return name, None, f"{name} returned invalid JSON"
    if not isinstance(payload, dict):
        return name, None, f"{name} returned invalid JSON"
    return name, payload, None


def sort_rows(payload: dict) -> None:
    payload["open"].sort(
        key=lambda item: (bool(item.get("alive")), item.get("opened_at") or item.get("updated_at") or ""),
        reverse=True,
    )
    payload["recent"].sort(key=lambda item: item.get("updated_at") or "", reverse=True)


def collect_all(*, include_peer: bool) -> dict:
    payload = collect()
    errors = [str(item) for item in (payload.pop("source_errors", []) or []) if item]
    payload = tag_host(payload, THIS_HOST)
    remote_rev = ""
    if include_peer:
        name, remote, error = fetch_peer()
        if error:
            errors.append(error)
        elif remote is not None and name:
            remote_rev = str(remote.get("grok_search_rev") or "")
            remote_errors = remote.get("source_errors") or []
            if isinstance(remote_errors, list):
                errors.extend(str(item) for item in remote_errors if item)
            tag_host(remote, name)
            payload["open"].extend(remote.get("open") or [])
            payload["recent"].extend(remote.get("recent") or [])
            sort_rows(payload)
    hosts = []
    for row in payload["open"] + payload["recent"]:
        host = row.get("host")
        if host and host not in hosts:
            hosts.append(host)
    payload["local_host"] = THIS_HOST
    payload["home_url"] = os.environ.get("AGENT_SESSIONS_HOME_URL", "").strip()
    payload["hosts"] = hosts
    config_error = apply_consolidate(payload)
    if config_error:
        errors.append(config_error)
    payload["peers_error"] = " · ".join(errors) or None
    payload["grok_search_rev"] = grok_search_stamp() + ("|" + remote_rev if include_peer else "")
    if include_peer:
        with _SEARCH_LOCK:
            _SEARCH_STATE["peer_rev"] = remote_rev
    return payload


def mutate_peer(action: str, sid: str, title: str = "", cli: str = "grok") -> None:
    peer = peer_ssh()
    if peer is None:
        raise ValueError("that session is not on this machine")
    name, ssh = peer
    args = [f"--{action}", sid]
    if cli != "grok":
        args.extend(["--cli", cli])
    if action == "rename":
        args.extend(["--title", title])
    command = [*ssh, remote_script_cmd(args)]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=20)
    if completed.returncode != 0:
        err = (completed.stderr or completed.stdout or "remote change failed").strip().splitlines()
        raise ValueError(f"{name}: {err[-1][:160] if err else 'remote change failed'}")


def hold_port_lease(port: int) -> None:
    directory = os.environ.get("AGENT_SESSIONS_PORT_CHECKOUT_DIR")
    if directory:
        root = Path(directory).expanduser()
        if root.is_dir():
            sys.path.insert(0, str(root))
    try:
        from port_checkout.registry import checkout, release
    except ImportError:
        return
    try:
        leased = checkout("agent-sessions", prefer=port, pid=os.getpid())
    except Exception as exc:
        print(f"port-checkout lease failed: {exc}", file=sys.stderr)
        return
    if leased != port:
        try:
            release("agent-sessions")
        except Exception as exc:
            print(f"port-checkout release failed: {exc}", file=sys.stderr)
        print(f"port-checkout offered {leased}, keeping configured port {port}", file=sys.stderr)


def proc_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode(errors="replace")


def proc_cwd(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""


def proc_fds(pid: int) -> list[str]:
    root = Path(f"/proc/{pid}/fd")
    found = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return found
    for entry in entries:
        try:
            found.append(os.readlink(entry))
        except OSError:
            continue
    return found


def proc_started_at(pid: int) -> str:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        after = stat.rsplit(")", 1)[1].split()
        start_ticks = int(after[19])
    except (OSError, IndexError, ValueError, KeyError):
        return ""
    started = time.time() - uptime + (start_ticks / ticks)
    return as_iso(started)


def as_iso(value) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        n = float(value)
        if n > 10_000_000_000:
            n /= 1000.0
        try:
            return datetime.fromtimestamp(n, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return ""
    text = str(value).strip()
    if not text:
        return ""
    if " " in text[:11] and "T" not in text[:20]:
        text = text.replace(" ", "T", 1)
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    candidate = re.sub(r"(\.\d{6})\d+", r"\1", candidate)
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def newest_db(root: Path, pattern: str, table: str) -> Path | None:
    if not root.is_dir():
        return None
    candidates = sorted(root.glob(pattern), key=lambda item: item.stat().st_mtime, reverse=True)
    for path in candidates:
        if path.name.endswith(("-shm", "-wal")):
            continue
        try:
            con = connect_ro(path)
        except sqlite3.Error:
            continue
        try:
            row = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            con.close()
        if row:
            return path
    return None


def blank_place() -> dict:
    return {"tty": "", "terminal": "", "tmux": False, "zellij": False, "ssh": False}


def place_of(info: dict | None) -> dict:
    if not info:
        return blank_place()
    return {
        "tty": info.get("tty") or "",
        "terminal": info.get("terminal") or "",
        "tmux": bool(info.get("tmux")),
        "zellij": bool(info.get("zellij")),
        "ssh": bool(info.get("ssh")),
    }


def text_from_item(raw: str) -> str:
    if not raw:
        return ""
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    if not isinstance(obj, dict):
        return ""
    if isinstance(obj.get("text"), str):
        return obj["text"]
    content = obj.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return ""


def workspace_path(raw) -> str:
    if not raw:
        return ""
    text = raw if isinstance(raw, str) else ""
    try:
        data = json.loads(text) if text.startswith("[") else text
    except json.JSONDecodeError:
        data = text
    if isinstance(data, list):
        data = data[0] if data else ""
    if not isinstance(data, str):
        return ""
    if data.startswith("file://"):
        return unquote(urlparse(data).path)
    return data


def header_hostport(value: str) -> tuple[str, int | None]:
    text = (value or "").strip()
    if "://" not in text:
        text = "//" + text
    parsed = urlparse(text)
    return (parsed.hostname or "").lower(), parsed.port


def post_is_same_origin(headers) -> bool:
    """Accept a mutation from the page that was just served, including through a reverse proxy.

    A browser POST always carries Origin. That host and port must match Host, so a
    page on another site cannot call the loopback port. A client with no Origin is
    accepted only when it called 127.0.0.1, localhost, or ::1 directly.
    """
    host_name, host_port = header_hostport(headers.get("Host") or "")
    origin = headers.get("Origin")
    if origin is None:
        return host_name in LOOPBACK_HOSTS
    if origin.strip().lower() == "null":
        return False
    origin_name, origin_port = header_hostport(origin)
    return bool(origin_name) and origin_name == host_name and origin_port == host_port


def live_sessions() -> tuple[dict[str, dict], dict[str, dict]]:
    """Map an open Codex rollout or Agy presence lock to the process holding it.

    The Codex app-server daemon stays up with no chat attached, so it is ignored.
    """
    codex: dict[str, dict] = {}
    agy: dict[str, dict] = {}
    proc = Path("/proc")
    if not proc.is_dir():
        return codex, agy
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        comm = proc_comm(pid)
        if comm not in ("codex", "agy"):
            continue
        if comm == "codex" and "app-server" in proc_cmdline(pid):
            continue
        info = where(pid)
        info.update({"pid": pid, "cwd": proc_cwd(pid), "opened_at": proc_started_at(pid)})
        for dest in proc_fds(pid):
            name = Path(dest).name
            if comm == "agy" and dest.endswith(".lock") and "/presence/" in dest:
                sid = name[:-5]
                if SID_RE.fullmatch(sid):
                    agy.setdefault(sid.lower(), info)
            elif comm == "codex" and dest.endswith(".jsonl") and "/.codex/sessions/" in dest:
                found = SID_RE.findall(name)
                if found:
                    codex.setdefault(found[-1].lower(), info)
    return codex, agy


def codex_bin() -> str:
    found = shutil.which("codex")
    if found:
        return found
    nvm = Path.home() / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        for candidate in sorted(nvm.glob("*/bin/codex"), reverse=True):
            if os.access(candidate, os.X_OK):
                return str(candidate)
    raise ValueError("codex is not installed on this machine")


def delete_codex(sid: str) -> None:
    if not SID_RE.fullmatch(sid or ""):
        raise ValueError("unknown session")
    if sid.lower() in live_sessions()[0]:
        raise ValueError("that session is still open; quit it in its terminal first")
    db = newest_db(CODEX_HOME, "state_*.sqlite", "threads")
    if db is None:
        raise ValueError("unknown session")
    con = connect_ro(db)
    try:
        row = con.execute("SELECT id FROM threads WHERE id = ?", (sid,)).fetchone()
    finally:
        con.close()
    if not row:
        raise ValueError("unknown session")
    completed = subprocess.run(
        [codex_bin(), "delete", "--force", sid],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        err = (completed.stderr or completed.stdout or "delete failed").strip().splitlines()
        raise ValueError(err[-1][:160] if err else "delete failed")


def agy_bin() -> str:
    candidates = (
        Path.home() / ".local/bin/agy",
        Path.home() / ".gemini/antigravity-cli/bin/agy",
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("agy")
    if found:
        return found
    raise ValueError("agy is not installed on this machine")


def agy_conversation_path(sid: str) -> Path:
    return AGY_HOME / "conversations" / f"{sid}.db"


def agy_conversation_exists(sid: str) -> bool:
    path = agy_conversation_path(sid)
    return path.is_file() and _contained(path, AGY_HOME / "conversations")


def purge_agy_leftovers(sid: str) -> None:
    """Drop a stale conversation_summaries row when the conversation file is gone."""
    if not SID_RE.fullmatch(sid or ""):
        raise ValueError("unknown session")
    db = AGY_HOME / "conversation_summaries.db"
    if not db.is_file():
        return
    try:
        con = sqlite3.connect(db, timeout=2)
    except sqlite3.Error:
        return
    try:
        con.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (sid,))
        try:
            con.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (sid,))
        except sqlite3.Error:
            pass
        con.commit()
    except sqlite3.Error:
        con.rollback()
        raise
    finally:
        con.close()


def delete_agy(sid: str) -> None:
    if not SID_RE.fullmatch(sid or ""):
        raise ValueError("unknown session")
    agy_live = live_sessions()[1]
    if sid in agy_live or sid.lower() in agy_live:
        raise ValueError("that session is still open; quit it in its terminal first")
    completed = subprocess.run(
        [agy_bin(), "conversations", "clean", "--yes", sid],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        err = (completed.stderr or completed.stdout or "delete failed").strip().splitlines()
        msg = err[-1][:160] if err else "delete failed"
        # Ghost summary rows outlive deleted conversation files. Treat "not found"
        # as success after purging the leftover index entry so the board clears.
        if "not found" in msg.lower():
            purge_agy_leftovers(sid)
            return
        raise ValueError(msg)
    purge_agy_leftovers(sid)


def delete_local(cli: str, sid: str) -> None:
    if cli == "codex":
        delete_codex(sid)
    elif cli == "agy":
        delete_agy(sid)
    elif cli == "grok":
        delete_session(sid)
    else:
        raise ValueError("unknown tool")


def delete_one(cli: str, sid: str, host: str) -> None:
    if cli not in CLIS:
        raise ValueError("unknown tool")
    peer = peer_ssh()
    peer_name = peer[0] if peer else None
    if host == THIS_HOST:
        delete_local(cli, sid)
    elif host == peer_name:
        mutate_peer("delete", sid, cli=cli)
    else:
        raise ValueError("unknown host")


def delete_bulk(items) -> dict:
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("bad request")
    deleted = 0
    failed: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            failed.append({"id": "", "host": "", "cli": "", "error": "bad item"})
            continue
        sid = str(item.get("id") or "")
        host = str(item.get("host") or THIS_HOST)
        cli = str(item.get("cli") or "grok")
        try:
            delete_one(cli, sid, host)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            failed.append({"id": sid, "host": host, "cli": cli, "error": str(exc)})
            continue
        deleted += 1
    return {"deleted": deleted, "failed": failed}


def codex_history(ids: set[str]) -> tuple[dict[str, str], dict[str, str], dict[str, int]]:
    users: dict[str, str] = {}
    agents: dict[str, str] = {}
    turns: dict[str, int] = {}
    if not ids:
        return users, agents, turns
    db = newest_db(CODEX_HOME, "thread_history_*.sqlite", "thread_items")
    if db is None:
        return users, agents, turns
    con = connect_ro(db)
    try:
        for thread_id, item_type, raw in con.execute(
            """
            WITH ranked AS (
                SELECT thread_id, item_type, substr(item_json, 1, 2500) AS item_json,
                       row_number() OVER (
                           PARTITION BY thread_id, item_type ORDER BY created_at_ms DESC
                       ) AS rn
                FROM thread_items
                WHERE item_type IN ('userMessage', 'agentMessage')
            )
            SELECT thread_id, item_type, item_json FROM ranked WHERE rn = 1
            """
        ):
            if thread_id not in ids:
                continue
            text = squash(text_from_item(raw or ""), 280 if item_type == "userMessage" else 220)
            if item_type == "userMessage":
                users[thread_id] = text
            else:
                agents[thread_id] = text
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'thread_turns'"
        ).fetchone():
            for thread_id, count in con.execute("SELECT thread_id, count(*) FROM thread_turns GROUP BY thread_id"):
                if thread_id in ids:
                    turns[thread_id] = int(count)
    finally:
        con.close()
    return users, agents, turns


def user_codex_thread(source: str) -> bool:
    text = source or ""
    return not text.startswith("{") and "subagent" not in text


def collect_codex(live: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    db = newest_db(CODEX_HOME, "state_*.sqlite", "threads")
    if db is None:
        open_rows = []
        for sid, info in live.items():
            open_rows.append(session_row(sid, info, title="Untitled session"))
        return open_rows, []
    con = connect_ro(db)
    try:
        stored = con.execute(
            """
            SELECT id, cwd, title, name, model, reasoning_effort, first_user_message, preview,
                   source, archived, created_at, updated_at, created_at_ms, updated_at_ms
            FROM threads
            """
        ).fetchall()
    finally:
        con.close()
    kept = []
    for row in stored:
        if row["archived"]:
            continue
        if not user_codex_thread(row["source"] or ""):
            continue
        kept.append(row)
    ids = {row["id"] for row in kept}
    users, agents, turns = codex_history(ids)
    open_rows = []
    recent = []
    seen: set[str] = set()
    for row in kept:
        sid = row["id"]
        seen.add(sid.lower())
        title = (row["name"] or "").strip() or (row["title"] or "").strip()
        if not title:
            title = squash(row["first_user_message"] or row["preview"] or "", 80)
        info = live.get(sid.lower())
        if not title and not info:
            continue
        you = users.get(sid) or ""
        if not you:
            preview = squash(row["preview"] or row["first_user_message"] or "", 280)
            if preview and preview != title:
                you = preview
        item = session_row(
            sid,
            info,
            title=title or "Untitled session",
            cwd=row["cwd"] or (info or {}).get("cwd") or "",
            model=row["model"] or "",
            effort=row["reasoning_effort"] or "",
            stats=f"{turns[sid]} turns" if turns.get(sid) else "",
            updated_at=as_iso(row["updated_at_ms"] or row["updated_at"]),
            opened_at=as_iso(row["created_at_ms"] or row["created_at"]),
            you_asked=you,
            last_turn=agents.get(sid) or "",
        )
        if info:
            open_rows.append(item)
        else:
            recent.append(item)
    for sid, info in live.items():
        if sid in seen:
            continue
        open_rows.append(session_row(sid, info, title="Untitled session"))
    return open_rows, recent


def session_row(sid: str, info: dict | None, **fields) -> dict:
    place = place_of(info)
    cwd = fields.get("cwd") or (info or {}).get("cwd") or ""
    alive = info is not None
    return {
        "id": sid,
        "cli": "codex",
        "title": fields.get("title") or "Untitled session",
        "cwd": cwd,
        "model": fields.get("model") or "",
        "effort": fields.get("effort") or "",
        "messages": 0,
        "stats": fields.get("stats") or "",
        "updated_at": fields.get("updated_at") or "",
        "last_turn": fields.get("last_turn") or "",
        "recap": "",
        "you_asked": fields.get("you_asked") or "",
        "resume": resume_cmd(cwd, sid, "codex"),
        "pid": (info or {}).get("pid"),
        "alive": alive,
        "opened_at": (info or {}).get("opened_at") or fields.get("opened_at") or "",
        "note": "",
        **place,
    }


def collect_agy(live: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    db = AGY_HOME / "conversation_summaries.db"
    stored = []
    if db.is_file():
        con = connect_ro(db)
        try:
            stored = con.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, killed, nesting_depth, parent_conversation_id
                FROM conversation_summaries
                """
            ).fetchall()
        finally:
            con.close()
    open_rows = []
    recent = []
    seen: set[str] = set()
    for row in stored:
        depth = row["nesting_depth"] or 0
        parent = (row["parent_conversation_id"] or "").strip()
        if int(depth) > 0 or parent:
            continue
        sid = row["conversation_id"]
        if not sid:
            continue
        seen.add(sid.lower())
        title = (row["title"] or "").strip() or squash(row["preview"] or "", 80)
        info = live.get(sid.lower())
        # Skip ghost summary rows whose conversation file is gone (unless live).
        if not info and not agy_conversation_exists(sid):
            continue
        if not title and not info:
            continue
        preview = squash(row["preview"] or "", 280)
        you = preview if preview and preview != title else ""
        cwd = workspace_path(row["workspace_uris"]) or (info or {}).get("cwd") or ""
        steps = row["step_count"] or 0
        item = {
            "id": sid,
            "cli": "agy",
            "title": title or "Untitled session",
            "cwd": cwd,
            "model": "",
            "effort": "",
            "messages": steps,
            "stats": f"{steps} steps" if steps else "",
            "updated_at": as_iso(row["last_modified_time"]),
            "last_turn": "",
            "recap": "",
            "you_asked": you,
            "resume": resume_cmd(cwd, sid, "agy"),
            "pid": (info or {}).get("pid"),
            "alive": info is not None,
            "opened_at": (info or {}).get("opened_at") or as_iso(row["last_modified_time"]),
            "note": "Stopped." if row["killed"] else "",
            **place_of(info),
        }
        if info:
            open_rows.append(item)
        else:
            recent.append(item)
    for sid, info in live.items():
        if sid in seen:
            continue
        cwd = info.get("cwd") or ""
        open_rows.append({
            "id": sid,
            "cli": "agy",
            "title": "Untitled session",
            "cwd": cwd,
            "model": "",
            "effort": "",
            "messages": 0,
            "stats": "",
            "updated_at": "",
            "last_turn": "",
            "recap": "",
            "you_asked": "",
            "resume": resume_cmd(cwd, sid, "agy"),
            "pid": info.get("pid"),
            "alive": True,
            "opened_at": info.get("opened_at") or "",
            "note": "",
            **place_of(info),
        })
    return open_rows, recent


def collect_grok() -> tuple[list[dict], list[dict]]:
    summaries = load_summaries()
    open_rows = []
    seen: set[str] = set()
    for entry in load_active():
        if not isinstance(entry, dict):
            continue
        sid = entry.get("session_id") or ""
        if not sid or sid in seen:
            continue
        seen.add(sid)
        pid = entry.get("pid") or 0
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            pid = 0
        alive = bool(pid) and is_grok(pid)
        loc = where(pid) if alive else {"tty": "", "terminal": "", "tmux": False, "zellij": False, "ssh": False}
        summary = summaries.get(sid) or {}
        base = row_from_summary(sid, summary, entry.get("cwd") or "")
        you = grok_you_asked(summary)
        base.update(loc)
        base.update({
            "pid": pid or None,
            "alive": alive,
            "opened_at": entry.get("opened_at") or "",
            "you_asked": you,
        })
        open_rows.append(base)

    recent = []
    for sid, summary in summaries.items():
        if sid in seen:
            continue
        item = row_from_summary(sid, summary, "")
        item.update({
            "pid": None,
            "alive": False,
            "opened_at": summary.get("created_at") or "",
            "you_asked": grok_you_asked(summary),
            "tty": "",
            "terminal": "",
            "tmux": False,
            "zellij": False,
            "ssh": False,
        })
        recent.append(item)
    return open_rows, recent


def guarded(label: str, fn):
    try:
        return fn(), None
    except (OSError, sqlite3.Error, ValueError) as exc:
        return ([], []), f"{label}: {exc}"


def collect() -> dict:
    errors = []
    try:
        codex_live, agy_live = live_sessions()
    except OSError as exc:
        codex_live, agy_live = {}, {}
        errors.append(f"Live processes: {exc}")
    grok_open, grok_recent = collect_grok()
    (codex_open, codex_recent), codex_error = guarded("Codex", lambda: collect_codex(codex_live))
    (agy_open, agy_recent), agy_error = guarded("Agy", lambda: collect_agy(agy_live))
    for item in (codex_error, agy_error):
        if item:
            errors.append(item)
    open_ids = {(row.get("cli"), row.get("id")) for row in grok_open + codex_open + agy_open}
    recent = [
        row for row in grok_recent + codex_recent + agy_recent
        if (row.get("cli"), row.get("id")) not in open_ids
    ]
    payload = {"open": grok_open + codex_open + agy_open, "recent": recent, "source_errors": errors}
    sort_rows(payload)
    return payload



def parse_bool(value) -> bool:
    return str(value).lower() in ("1", "true", "yes")


def parse_iso(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (ValueError, TypeError):
        return None


SEARCH_FIELDS = ("title", "cwd", "you_asked", "last_turn", "recap", "model", "id", "host", "cli")


def grok_search_stamp() -> str:
    db = SESSIONS / "session_search.sqlite"
    try:
        st = db.stat()
    except OSError:
        return "0"
    return f"{st.st_mtime_ns}:{st.st_size}"


def _open_search_db(db: Path) -> sqlite3.Connection | None:
    try:
        return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        try:
            con = sqlite3.connect(db, timeout=2)
            con.execute("PRAGMA query_only=ON")
            return con
        except sqlite3.Error:
            return None


def grok_search_texts() -> dict[str, str]:
    stamp = grok_search_stamp()
    with _SEARCH_LOCK:
        if _SEARCH_STATE["stamp"] == stamp:
            return _SEARCH_STATE["texts"]
    texts: dict[str, str] = {}
    db = SESSIONS / "session_search.sqlite"
    if db.is_file():
        con = _open_search_db(db)
        if con is not None:
            try:
                for sid, content in con.execute("SELECT session_id, content FROM session_docs"):
                    if isinstance(sid, str) and isinstance(content, str) and content:
                        texts[sid] = content
            except sqlite3.Error:
                texts = {}
            finally:
                con.close()
    with _SEARCH_LOCK:
        _SEARCH_STATE["stamp"] = stamp
        _SEARCH_STATE["texts"] = texts
        return texts


def fetch_peer_corpus() -> tuple[dict[str, str], bool]:
    peer = peer_ssh()
    if peer is None:
        return {}, False
    _name, ssh = peer
    try:
        completed = subprocess.run(
            [*ssh, remote_script_cmd(["--grok-corpus"])],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, False
    if completed.returncode != 0:
        return {}, False
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return {}, False
    raw = payload.get("texts") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return {}, False
    texts = {sid: text for sid, text in raw.items() if isinstance(sid, str) and isinstance(text, str) and text}
    return texts, True


def peer_corpus_texts() -> tuple[dict[str, str], bool]:
    with _SEARCH_LOCK:
        rev = _SEARCH_STATE["peer_rev"]
        if not rev:
            return {}, True
        if _SEARCH_STATE["peer_stamp"] == rev:
            return dict(_SEARCH_STATE["peer_texts"]), True
        if time.time() < _SEARCH_STATE["peer_fail_until"]:
            return dict(_SEARCH_STATE["peer_texts"]), False
    texts, ok = fetch_peer_corpus()
    with _SEARCH_LOCK:
        if ok and _SEARCH_STATE["peer_rev"] == rev:
            _SEARCH_STATE["peer_stamp"] = rev
            _SEARCH_STATE["peer_texts"] = texts
            _SEARCH_STATE["peer_fail_until"] = 0.0
            return dict(texts), True
        if not ok:
            _SEARCH_STATE["peer_fail_until"] = time.time() + 30
        return dict(_SEARCH_STATE["peer_texts"]), False


def grok_corpus_payload() -> dict:
    texts = dict(grok_search_texts())
    with _SEARCH_LOCK:
        peer_rev = _SEARCH_STATE["peer_rev"]
    complete = True
    if peer_rev:
        peer_texts, complete = peer_corpus_texts()
        texts.update(peer_texts)
    return {"rev": grok_search_stamp() + "|" + peer_rev, "texts": texts, "complete": complete}


def deletable_index(snapshot) -> dict:
    """Closed chats, including a Grok row still listed as open after its process exited."""
    found = {}
    rows = list(snapshot.get("open") or []) + list(snapshot.get("recent") or [])
    for row in rows:
        if not isinstance(row, dict) or row.get("alive"):
            continue
        key = (row.get("cli") or "grok", row.get("id"), row.get("host") or THIS_HOST)
        if not SID_RE.fullmatch(str(key[1] or "")):
            continue
        found[key] = row
    return found


def filter_and_paginate(payload, *, cli=None, host="", machine="", q="", cwd="",
                        older_than_days=None, newer_than_days=None, kind="all", limit=None, offset=0):
    clis = cli.split(",") if isinstance(cli, str) and cli else (cli or [])
    if any(tool not in CLIS for tool in clis):
        raise ValueError("unknown cli")
    if machine not in ("", "desktop", "laptop", "both") or kind not in ("open", "recent", "all"):
        raise ValueError("invalid machine or kind")
    try:
        offset = int(offset)
        limit = int(limit) if limit is not None else None
        older_than_days = float(older_than_days) if older_than_days is not None else None
        newer_than_days = float(newer_than_days) if newer_than_days is not None else None
    except (ValueError, TypeError, OverflowError):
        raise ValueError("invalid pagination or age") from None
    if offset < 0 or (limit is not None and limit < 0):
        raise ValueError("limit and offset must be non-negative")
    if any(n is not None and (not math.isfinite(n) or n < 0) for n in (older_than_days, newer_than_days)):
        raise ValueError("ages must be finite and non-negative")
    now = datetime.now(timezone.utc)
    peer = peer_ssh()
    peer_name = peer[0] if peer else None
    needle = str(q or "")
    local_texts: dict[str, str] = {}
    peer_texts: dict[str, str] = {}
    if needle:
        listed = [row for key in ("open", "recent") for row in payload.get(key, []) if isinstance(row, dict)]
        if any(row.get("cli") == "grok" for row in listed):
            local_texts = grok_search_texts()
            if any(row.get("cli") == "grok" and str(row.get("host") or THIS_HOST) != THIS_HOST for row in listed):
                peer_texts, _fresh = peer_corpus_texts()
    def matches(row):
        hostname = str(row.get("host") or "")
        if clis and row.get("cli") not in clis:
            return False
        if host and hostname != host:
            return False
        if machine == "desktop" and hostname != THIS_HOST:
            return False
        if machine == "laptop" and hostname != peer_name and "laptop" not in hostname.lower():
            return False
        if str(cwd).lower() not in str(row.get("cwd") or "").lower():
            return False
        if needle:
            hay = "\n".join(str(row.get(key) or "") for key in SEARCH_FIELDS)
            extra = ""
            if row.get("cli") == "grok":
                sid = str(row.get("id") or "")
                pool = local_texts if str(row.get("host") or THIS_HOST) == THIS_HOST else peer_texts
                extra = pool.get(sid, "")
            if needle.lower() not in hay.lower() and needle.lower() not in extra.lower():
                return False
        if older_than_days is not None or newer_than_days is not None:
            stamp = parse_iso(row.get("updated_at")) or parse_iso(row.get("opened_at"))
            if stamp is None:
                return False
            age = (now - stamp).total_seconds() / 86400
            if older_than_days is not None and age < older_than_days:
                return False
            if newer_than_days is not None and age > newer_than_days:
                return False
        return True
    result = dict(payload)
    for key in ("open", "recent"):
        rows = [row for row in payload.get(key, []) if matches(row)]
        if (kind == "open" and key == "recent") or (kind == "recent" and key == "open"):
            rows = []
        result["total_" + key] = len(rows)
        result[key] = rows[offset:offset + limit if limit is not None else None]
    result["hosts"] = list(dict.fromkeys(row["host"] for row in result["open"] + result["recent"] if row.get("host")))
    return result


FILTER_KEYS = ("cli", "host", "machine", "q", "cwd", "older_than_days", "newer_than_days", "kind", "limit", "offset")


def parse_session_filters(qs):
    return not parse_bool((qs.get("no_peer") or [""])[-1]), {
        key: values[-1] for key, values in qs.items() if key in FILTER_KEYS and values
    }


def safe_child(root: Path, *parts: str) -> Path:
    target = root.joinpath(*parts).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError("unknown session")
    return target


def json_lines(path):
    try:
        with path.open() as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        yield item
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def transcript_local(cli, sid):
    turns = []
    def add(role, text):
        if isinstance(text, str) and text.strip():
            turns.append({"role": role, "text": text.strip()})
    if cli == "grok":
        path = session_path(sid)
        last_key = None
        for obj in json_lines(safe_child(path, "updates.jsonl")):
            update = (obj.get("params") or {}).get("update") or {}
            kind = update.get("sessionUpdate")
            if kind not in ("user_message_chunk", "agent_message_chunk"):
                last_key = None
                continue
            content = update.get("content") or {}
            text = content.get("text") or ""
            if not isinstance(text, str) or not text:
                continue
            role = "user" if kind == "user_message_chunk" else "assistant"
            index = (content.get("_meta") or {}).get("promptIndex", update.get("promptIndex"))
            key = (role, index)
            if turns and key == last_key:
                turns[-1]["text"] += text
            else:
                turns.append({"role": role, "text": text})
            last_key = key
        if not turns:
            summary = load_json(safe_child(path, "summary.json")) or {}
            add("assistant", summary.get("last_turn_summary") or summary.get("last_recap") or summary.get("session_summary"))
    elif cli == "codex":
        db = newest_db(CODEX_HOME, "thread_history_*.sqlite", "thread_items")
        if db:
            con = connect_ro(db)
            try:
                for row in con.execute("SELECT item_type, item_json FROM thread_items WHERE thread_id = ? AND item_type IN ('userMessage', 'agentMessage') ORDER BY created_at_ms", (sid,)):
                    add("user" if row[0] == "userMessage" else "assistant", text_from_item(row[1] or ""))
            finally:
                con.close()
    else:
        path = safe_child(AGY_HOME / "brain", sid, ".system_generated", "logs", "transcript.jsonl")
        for obj in json_lines(path):
            kind = obj.get("type") or obj.get("stepType") or obj.get("step_type")
            content = obj.get("content") or obj.get("text")
            if content is None:
                data = obj.get("userInput") if kind == "USER_INPUT" else obj.get("plannerResponse")
                if isinstance(data, dict):
                    content = data.get("content") or data.get("text")
            if isinstance(content, dict):
                content = content.get("text") or content.get("content")
            if kind == "USER_INPUT" and isinstance(content, str):
                content = re.sub(r"^\s*<USER_REQUEST>\s*", "", content)
                content = re.sub(r"\s*</USER_REQUEST>\s*$", "", content)
                add("user", content)
            elif kind == "PLANNER_RESPONSE":
                add("assistant", content)
        if not turns:
            db = AGY_HOME / "conversation_summaries.db"
            if db.is_file():
                con = connect_ro(db)
                try:
                    row = con.execute("SELECT preview FROM conversation_summaries WHERE conversation_id = ?", (sid,)).fetchone()
                    if row:
                        add("user", row[0])
                finally:
                    con.close()
    return turns


def inspect_session(cli, sid, *, max_turns=40, max_chars=1200, host="", include_peer=True):
    if cli not in CLIS or not SID_RE.fullmatch(sid or ""):
        return None
    max_turns, max_chars = int(max_turns), int(max_chars)
    if not 1 <= max_turns <= 200 or max_chars < 1:
        raise ValueError("max_turns must be 1..200 and max_chars must be positive")
    if not host or host == THIS_HOST:
        snapshot = collect_all(include_peer=False)
        session = next((row for row in snapshot["open"] + snapshot["recent"]
                        if row.get("cli") == cli and row.get("id") == sid), None)
        if session:
            turns = transcript_local(cli, sid)
            selected = turns[-max_turns:]
            truncated = len(selected) < len(turns) or any(len(t["text"]) > max_chars for t in selected)
            return {"session": session, "turns": [{**t, "text": t["text"][:max_chars]} for t in selected],
                    "total_turns": len(turns), "truncated": truncated}
    peer = peer_ssh() if include_peer else None
    if peer and (not host or host == peer[0]):
        completed = subprocess.run([*peer[1], remote_script_cmd([
            "--inspect", sid, "--cli", cli, "--max-turns", str(max_turns),
            "--max-chars", str(max_chars), "--no-peer"])], capture_output=True, text=True, timeout=20)
        if completed.returncode == 0:
            result = json.loads(completed.stdout)
            if isinstance(result, dict) and "session" in result:
                result["session"]["host"] = peer[0]
                result["session"]["local"] = False
                return result
    return None


def bulk_request(payload):
    dry = parse_bool(payload.get("dryRun")) or parse_bool(payload.get("dry_run"))
    filters = payload.get("filter")
    if filters is None and not dry:
        return delete_bulk(payload.get("items"))
    snapshot = collect_all(include_peer=True)
    def identity(row):
        return (row.get("cli") or "grok", row.get("id"), row.get("host") or THIS_HOST)
    closed = deletable_index(snapshot)
    if filters is not None:
        if not isinstance(filters, dict) or not any(key in FILTER_KEYS and key not in ("kind", "limit", "offset") and value not in (None, "", []) for key, value in filters.items()):
            raise ValueError("filter requires at least one selection criterion")
        if any(key not in FILTER_KEYS for key in filters):
            raise ValueError("unknown filter")
        view = filter_and_paginate(snapshot, **{**filters, "kind": "all"})
        selected = [row for row in view["open"] + view["recent"] if not row.get("alive")]
        items = [dict(id=row["id"], cli=row.get("cli", "grok"), host=row.get("host", THIS_HOST)) for row in selected if identity(row) in closed]
    else:
        items = payload.get("items") or []
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    valid, failed, seen = [], [], set()
    for item in items:
        if not isinstance(item, dict):
            failed.append({"error": "bad item"})
            continue
        key = identity(item)
        normalized = dict(cli=key[0], id=key[1], host=key[2])
        if key not in closed or not SID_RE.fullmatch(str(key[1] or "")):
            failed.append({**normalized, "error": "unknown or open session"})
        elif key not in seen:
            seen.add(key)
            valid.append(normalized)
    if dry:
        return {"dry_run": True, "would_delete": valid, "would_delete_count": len(valid), "failed": failed}
    result = delete_bulk(valid)
    result["failed"] = failed + result["failed"]
    return result


def api_schema():
    return {
        "local_host": THIS_HOST,
        "home_url": os.environ.get("AGENT_SESSIONS_HOME_URL", "").strip(),
        "endpoints": {
            "GET /api/sessions": {"params": {"cli": "comma-separated grok,codex,agy", "host": "hostname", "machine": "desktop (local host)|laptop (configured peer or hostname containing laptop)|both", "q": "case-insensitive substring across session fields and the Grok search index", "cwd": "case-insensitive substring", "older_than_days": "non-negative finite float; minimum age", "newer_than_days": "non-negative finite float; maximum age", "kind": "open|recent|all; default all", "limit": "non-negative integer; per list", "offset": "non-negative integer; default 0; per list", "no_peer": "1|true|yes; default false"},
                                  "returns": "open, recent, hosts, local_host, home_url, peers_error, grok_search_rev, total_open, total_recent (before pagination). A row may include group when a local consolidate rule matches; cwd and resume stay unchanged"},
            "GET /api/grok-corpus": {"returns": "rev, texts (session id to indexed chat text), complete"},
            "GET /api/sessions/<cli>/<id>": {"params": {"max_turns": "1..200; default 40", "max_chars": "positive integer; default 1200", "host": "hostname", "no_peer": "boolean"}, "returns": "session, turns [{role,text}], total_turns, truncated; 404 if missing"},
            "GET /api/schema": {},
            "POST /api/delete": {"body": {"id": "UUID", "cli": "grok|codex|agy; default grok", "host": "default local", "refresh": "boolean; default true"}},
            "POST /api/rename": {"body": {"id": "UUID", "title": "1..80 characters", "cli": "grok", "host": "default local", "refresh": "boolean; default true"}},
            "POST /api/delete-bulk": {"body": {"items": "[{id,cli,host}]", "filter": "session filters; closed recent only; requires criterion", "dryRun/dry_run": "boolean; validates without deleting", "refresh": "boolean; default true"}},
        },
        "cli_flags": ["--port", "--dump", "--no-open", "--no-peer", "--cli", "--rename", "--title", "--delete", "--inspect", "--q", "--cwd-filter", "--older-than-days", "--newer-than-days", "--limit", "--max-turns", "--max-chars", "--grok-corpus"],
        "config": {"path": "~/.config/agent-sessions/config.json", "override": "AGENT_SESSIONS_CONFIG", "consolidate": "list of absolute directory prefixes or globs. Matching sessions share one directory group named from the literal prefix"},
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 64000:
            raise ValueError("bad request")
        data = json.loads(self.rfile.read(n))
        if not isinstance(data, dict):
            raise ValueError("bad request")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/schema" or path == "/api/grok-corpus" or path == "/api/sessions" or path.startswith("/api/sessions/"):
            try:
                qs = parse_qs(parsed.query)
                if path == "/api/grok-corpus":
                    body = grok_corpus_payload()
                elif path == "/api/schema":
                    body = api_schema()
                elif path == "/api/sessions":
                    include_peer, filters = parse_session_filters(qs)
                    filter_and_paginate({"open": [], "recent": []}, **filters)
                    body = filter_and_paginate(collect_all(include_peer=include_peer), **filters)
                else:
                    parts = path.split("/")
                    if len(parts) != 5:
                        raise ValueError("invalid session path")
                    body = inspect_session(unquote(parts[3]), unquote(parts[4]),
                        max_turns=(qs.get("max_turns") or [40])[-1],
                        max_chars=(qs.get("max_chars") or [1200])[-1],
                        host=(qs.get("host") or [""])[-1],
                        include_peer=not parse_bool((qs.get("no_peer") or [""])[-1]))
                self.send_bytes(200 if body is not None else 404,
                    json.dumps(body if body is not None else {"error": "session not found"}).encode(), "application/json")
            except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
                self.send_bytes(400, json.dumps({"error": str(exc)}).encode(), "application/json")
            return
        if path in ("/", "/index.html"):
            page = STATIC_DIR / "index.html"
            if not page.is_file():
                self.send_error(404)
                return
            self.send_bytes(200, page.read_bytes(), STATIC_TYPES[".html"])
            return
        if path.startswith("/static/"):
            name = unquote(path[len("/static/"):])
            target = (STATIC_DIR / name).resolve()
            root = STATIC_DIR.resolve()
            if target.parent != root or not target.is_file() or target.suffix not in STATIC_TYPES:
                self.send_error(404)
                return
            self.send_bytes(200, target.read_bytes(), STATIC_TYPES[target.suffix])
            return
        self.send_error(404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path in ("/api/rename", "/api/delete", "/api/delete-bulk") and not post_is_same_origin(self.headers):
            self.send_bytes(403, b'{"error": "cross-origin POST forbidden"}', "application/json")
            return
        try:
            payload = self.read_json()
            if path == "/api/delete-bulk":
                result = bulk_request(payload)
                body = {} if result.get("dry_run") else (collect_all(include_peer=True) if payload.get("refresh", True) is not False else {"ok": True})
                body.update(result)
                self.send_bytes(200, json.dumps(body).encode(), "application/json")
                return
            sid = str(payload.get("id") or "")
            host = str(payload.get("host") or THIS_HOST)
            cli = str(payload.get("cli") or "grok")
            if cli not in CLIS:
                raise ValueError("unknown tool")
            peer = peer_ssh()
            peer_name = peer[0] if peer else None
            if path == "/api/rename":
                if cli != "grok":
                    raise ValueError("rename is only available for Grok sessions")
                if host == THIS_HOST:
                    rename_session(sid, str(payload.get("title") or ""))
                elif host == peer_name:
                    mutate_peer("rename", sid, str(payload.get("title") or ""), cli)
                else:
                    raise ValueError("unknown host")
            elif path == "/api/delete":
                delete_one(cli, sid, host)
            else:
                self.send_bytes(404, b'{"error":"not found"}', "application/json")
                return
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            self.send_bytes(400, json.dumps({"error": str(exc)}).encode(), "application/json")
            return
        body = collect_all(include_peer=True) if payload.get("refresh", True) is not False else {"ok": True}
        self.send_bytes(200, json.dumps(body).encode(), "application/json")


def serve(port: int, open_browser: bool) -> None:
    if port == PREFERRED_PORT:
        hold_port_lease(port)
    ThreadingHTTPServer.allow_reuse_address = True
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        raise SystemExit(f"could not bind 127.0.0.1:{port}: {exc}") from exc
    url = f"http://127.0.0.1:{port}/"
    print(url, flush=True)
    if open_browser:
        subprocess.Popen(
            ["xdg-open", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent Sessions: show open Grok, Codex, and Agy chats, where they are, and their context")
    parser.add_argument("--port", type=int, default=PREFERRED_PORT)
    parser.add_argument("--dump", action="store_true", help="print JSON and exit")
    parser.add_argument("--no-open", action="store_true", help="do not open a browser")
    parser.add_argument("--no-peer", action="store_true", help="do not query the other machine")
    parser.add_argument("--cli", choices=CLIS, default=None, help="tool for --dump, --rename, --delete, or --inspect")
    parser.add_argument("--rename", metavar="ID", help="rename a local Grok session and exit")
    parser.add_argument("--title", help="new title for --rename")
    parser.add_argument("--delete", metavar="ID", help="delete a local Grok, Codex, or Agy session and exit")
    parser.add_argument("--inspect", metavar="ID", help="print session transcript JSON and exit")
    parser.add_argument("--max-turns", type=int, default=40)
    parser.add_argument("--max-chars", type=int, default=1200)
    parser.add_argument("--q", default="")
    parser.add_argument("--cwd-filter", default="")
    parser.add_argument("--older-than-days", type=float)
    parser.add_argument("--newer-than-days", type=float)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--grok-corpus", action="store_true", help="print the local Grok search corpus as JSON and exit")
    args = parser.parse_args()
    if args.grok_corpus:
        json.dump({"rev": grok_search_stamp(), "texts": grok_search_texts()}, sys.stdout)
        sys.stdout.write("\n")
        return
    if args.inspect or args.rename or args.delete:
        effective_cli = args.cli or "grok"
    if args.inspect:
        try:
            result = inspect_session(effective_cli, args.inspect, max_turns=args.max_turns,
                                     max_chars=args.max_chars, include_peer=not args.no_peer)
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.error(str(exc))
        json.dump(result or {"error": "session not found"}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        if result is None:
            raise SystemExit(1)
        return
    if args.rename:
        if effective_cli != "grok":
            raise SystemExit("rename is only available for Grok sessions")
        rename_session(args.rename, args.title or "")
        return
    if args.delete:
        delete_local(effective_cli, args.delete)
        return
    if args.dump:
        try:
            filters = dict(q=args.q, cwd=args.cwd_filter, older_than_days=args.older_than_days,
                           newer_than_days=args.newer_than_days, limit=args.limit)
            if args.cli is not None:
                filters["cli"] = args.cli
            filter_and_paginate({"open": [], "recent": []}, **filters)
            result = filter_and_paginate(collect_all(include_peer=not args.no_peer), **filters)
        except ValueError as exc:
            parser.error(str(exc))
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return
    serve(args.port, open_browser=not args.no_open)


if __name__ == "__main__":
    main()
