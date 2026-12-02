"""Headless seats: one activation of a model CLI = one subprocess that reads a prompt on stdin and returns JSON.

Invocation patterns follow ai-jury and ai-counsel (prompt on stdin, never argv; read-only sandbox; the CLI's own
login, no API keys), each verified against the versions installed here:

* Claude Code 2.1  ``claude -p --output-format json --json-schema ... --permission-mode dontAsk --allowedTools ...``
* Codex CLI 0.167  ``codex --search exec -s read-only --output-schema FILE -o FILE -``
* Antigravity 1.5  ``agy --input-format stream-json --output-format stream-json --json-schema FILE`` (one NDJSON frame)

Every seat is asked for the same JSON object (``CONTRIBUTION_SCHEMA``); the CLI enforces it. Each CLI's own
session id is kept so the next activation resumes the same conversation and the seat remembers what it read.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONTRIBUTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["messages", "evidence", "proposal", "votes", "withdraw"],
    "properties": {
        "withdraw": {"type": "boolean"},
        "messages": {"type": "array", "items": {"type": "string"}},
        "evidence": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["ref", "description"],
            "properties": {"ref": {"type": "string"}, "description": {"type": "string"}}}},
        "proposal": {"type": ["string", "null"]},
        "votes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["proposal", "stance", "rationale"],
            "properties": {"proposal": {"type": "integer"},
                           "stance": {"type": "string", "enum": ["agree", "disagree"]},
                           "rationale": {"type": "string"}}}},
    },
}

READ_ONLY_CLAUDE_TOOLS = "Read,Grep,Glob,WebSearch,WebFetch"
DEFAULT_MODELS = {"claude": None, "codex": None, "agy": "gemini-4-neon-high"}


@dataclass
class RunResult:
    ok: bool
    text: str = ""
    structured: dict[str, Any] | None = None
    session_ref: str | None = None
    error: str | None = None
    duration: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)


# ---- executables -------------------------------------------------------------------------------------------
def _newest(pattern: str) -> str | None:
    hits = [p for p in glob.glob(pattern) if os.path.isfile(p)]
    return max(hits, key=os.path.getmtime) if hits else None


def find_executable(adapter: str) -> str | None:
    override = os.environ.get(f"ROUNDTABLE_{adapter.upper()}")
    if override:
        return override
    local = os.environ.get("LOCALAPPDATA", "")
    home = str(Path.home())
    if adapter == "codex":
        # The Codex desktop app ships codex.exe without putting it on PATH.
        return (shutil.which("codex") or _newest(os.path.join(local, "OpenAI", "Codex", "bin", "*", "codex.exe"))
                or _newest(os.path.join(home, ".vscode", "extensions", "openai.chatgpt-*", "bin", "*", "codex.exe")))
    if adapter == "agy":
        return shutil.which("agy") or _newest(os.path.join(local, "agy", "bin", "agy.exe"))
    if adapter == "claude":
        return shutil.which("claude") or _newest(os.path.join(home, ".local", "bin", "claude.exe"))
    return None


# ---- process handling --------------------------------------------------------------------------------------
_running: dict[str, list[subprocess.Popen]] = {}
_running_lock = threading.Lock()


def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20)
        else:
            proc.kill()
    except Exception:
        proc.kill()


def kill_all(tag: str) -> None:
    """Stop every running seat of one discussion."""
    with _running_lock:
        procs = list(_running.get(tag, []))
    for p in procs:
        _kill_tree(p)


def _spawn(argv: list[str], stdin_text: str, cwd: str | None, timeout: float, log_base: Path, tag: str,
           env: dict[str, str] | None = None) -> tuple[int | None, str, str, float]:
    """Run to completion. stdout/stderr go to files (no pipe deadlock, and a record of the activation)."""
    log_base.parent.mkdir(parents=True, exist_ok=True)
    out_path, err_path = log_base.with_suffix(".stdout"), log_base.with_suffix(".stderr")
    log_base.with_suffix(".prompt").write_text(stdin_text, encoding="utf-8")
    log_base.with_suffix(".argv").write_text(json.dumps(argv, indent=1), encoding="utf-8")
    t0 = time.time()
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=out, stderr=err, cwd=cwd or None, env=env,
                                creationflags=flags)
        with _running_lock:
            _running.setdefault(tag, []).append(proc)
        try:
            try:
                proc.communicate(stdin_text.encode("utf-8"), timeout=timeout)
                code: int | None = proc.returncode
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                proc.wait(timeout=30)
                code = None
        finally:
            with _running_lock:
                _running.get(tag, []).remove(proc)
    read = lambda p: p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
    return code, read(out_path), read(err_path), time.time() - t0


def extract_json(text: str) -> dict[str, Any] | None:
    """The first top-level JSON object in ``text`` (models sometimes wrap it in a code fence or prose)."""
    text = text.strip()
    if not text:
        return None
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    while start != -1:
        try:
            v, _ = json.JSONDecoder().raw_decode(text[start:])
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
        start = text.find("{", start + 1)
    return None


# ---- adapters ----------------------------------------------------------------------------------------------
@dataclass
class Activation:
    prompt: str
    workdir: str | None
    read_dirs: list[str]
    model: str | None
    effort: str | None
    session_ref: str | None
    timeout: float
    log_base: Path
    tag: str
    web: bool = True


def run_claude(a: Activation) -> RunResult:
    exe = find_executable("claude")
    if not exe:
        return RunResult(False, error="claude CLI not found")
    argv = [exe, "-p", "--output-format", "json", "--permission-mode", "dontAsk",
            "--allowedTools", READ_ONLY_CLAUDE_TOOLS if a.web else "Read,Grep,Glob",
            "--strict-mcp-config", "--json-schema", json.dumps(CONTRIBUTION_SCHEMA)]
    if a.model:
        argv += ["--model", a.model]
    if a.effort:
        argv += ["--effort", a.effort]
    if a.session_ref:
        argv += ["--resume", a.session_ref]
    for d in a.read_dirs:
        argv += ["--add-dir", d]
    # A seat is its own session: do not let it inherit the convening session's identity or host wiring.
    env = {k: v for k, v in os.environ.items()
           if not (k == "CLAUDECODE" or k.startswith(("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_")))}
    code, out, err, dur = _spawn(argv, a.prompt, a.workdir, a.timeout, a.log_base, a.tag, env)
    if code is None:
        return RunResult(False, error=f"timed out after {a.timeout:.0f}s", duration=dur)
    data = extract_json(out)
    if not data:
        return RunResult(False, error=f"exit {code}: {(err or out).strip()[-400:]}", duration=dur)
    sid = data.get("session_id")
    if data.get("is_error") or code != 0:
        return RunResult(False, error=str(data.get("result") or err.strip()[-400:]), duration=dur, session_ref=sid)
    structured = data.get("structured_output")
    return RunResult(True, text=str(data.get("result") or ""),
                     structured=structured if isinstance(structured, dict) else None, session_ref=sid,
                     duration=dur, usage={"cost_usd": data.get("total_cost_usd"), "turns": data.get("num_turns")})


_CODEX_SESSION = re.compile(r"^session id:\s*([0-9a-f-]{20,})", re.M)
_CODEX_TOKENS = re.compile(r"tokens used\s*\n\s*([\d,]+)")


def run_codex(a: Activation) -> RunResult:
    exe = find_executable("codex")
    if not exe:
        return RunResult(False, error="codex CLI not found")
    schema_path = a.log_base.with_suffix(".schema.json")
    last_path = a.log_base.with_suffix(".last")
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    schema_path.write_text(json.dumps(CONTRIBUTION_SCHEMA), encoding="utf-8")
    if last_path.exists():
        last_path.unlink()
    argv = [exe]
    if a.web:
        argv.append("--search")
    argv.append("exec")
    if a.session_ref:
        argv += ["resume", a.session_ref, "-c", 'sandbox_mode="read-only"']
    else:
        argv += ["-s", "read-only"]
    argv += ["--skip-git-repo-check", "--output-schema", str(schema_path), "-o", str(last_path)]
    if a.model:
        argv += ["-m", a.model]
    if a.effort:
        argv += ["-c", f'model_reasoning_effort="{a.effort}"']
    argv.append("-")
    code, out, err, dur = _spawn(argv, a.prompt, a.workdir, a.timeout, a.log_base, a.tag)
    if code is None:
        return RunResult(False, error=f"timed out after {a.timeout:.0f}s", duration=dur)
    m = _CODEX_SESSION.search(err)
    sid = m.group(1) if m else a.session_ref
    text = last_path.read_text(encoding="utf-8", errors="replace") if last_path.exists() else ""
    if code != 0 or not text.strip():
        return RunResult(False, error=f"exit {code}: {err.strip()[-400:]}", duration=dur, session_ref=sid)
    tok = _CODEX_TOKENS.search(err)
    return RunResult(True, text=text, structured=extract_json(text), session_ref=sid, duration=dur,
                     usage={"tokens": int(tok.group(1).replace(",", "")) if tok else None})


def run_agy(a: Activation) -> RunResult:
    exe = find_executable("agy")
    if not exe:
        return RunResult(False, error="agy CLI not found")
    schema_path = a.log_base.with_suffix(".schema.json")
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    schema_path.write_text(json.dumps(CONTRIBUTION_SCHEMA), encoding="utf-8")
    argv = [exe, "--input-format", "stream-json", "--output-format", "stream-json",
            "--model", a.model or DEFAULT_MODELS["agy"], "--json-schema", str(schema_path)]
    if a.session_ref:
        argv += ["--conversation", a.session_ref]
    for d in a.read_dirs:
        argv += ["--add-dir", d]
    frame = json.dumps({"event": "user", "message": {"role": "user", "content": a.prompt}}) + "\n"
    code, out, err, dur = _spawn(argv, frame, a.workdir, a.timeout, a.log_base, a.tag)
    if code is None:
        return RunResult(False, error=f"timed out after {a.timeout:.0f}s", duration=dur)
    sid, result = a.session_ref, None
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("event") == "init":
            sid = ev.get("conversation_id") or sid
        elif ev.get("event") == "result":
            result = ev.get("result") or {}
    if result is None or result.get("status") != "SUCCESS":
        detail = json.dumps(result)[-400:] if result else (err or out).strip()[-400:]
        return RunResult(False, error=f"exit {code}: {detail}", duration=dur, session_ref=sid)
    structured = result.get("structured_output")
    text = str(result.get("response") or "")
    return RunResult(True, text=text, structured=structured if isinstance(structured, dict) else extract_json(text),
                     session_ref=sid, duration=dur, usage=result.get("usage") or {})


RUNNERS = {"claude": run_claude, "codex": run_codex, "agy": run_agy}


def normalize(result: RunResult) -> dict[str, Any]:
    """A seat's contribution in canonical form. Unparseable output is kept as a plain message, never dropped."""
    data = result.structured or extract_json(result.text)
    if not isinstance(data, dict) or not ({"messages", "votes", "proposal", "evidence"} & set(data)):
        return {"messages": [result.text.strip()] if result.text.strip() else [], "evidence": [], "proposal": None,
                "votes": [], "withdraw": False}
    messages = [m.strip() for m in (data.get("messages") or []) if isinstance(m, str) and m.strip()]
    evidence = [{"ref": str(e.get("ref", "")).strip(), "description": str(e.get("description", "")).strip()}
                for e in (data.get("evidence") or []) if isinstance(e, dict) and str(e.get("ref", "")).strip()]
    proposal = data.get("proposal")
    proposal = proposal.strip() if isinstance(proposal, str) and proposal.strip() else None
    votes = []
    for v in data.get("votes") or []:
        if isinstance(v, dict) and v.get("stance") in ("agree", "disagree"):
            try:
                votes.append({"proposal": int(v.get("proposal")), "stance": v["stance"],
                              "rationale": str(v.get("rationale", "")).strip()})
            except (TypeError, ValueError):
                continue
    return {"messages": messages, "evidence": evidence, "proposal": proposal, "votes": votes,
            "withdraw": data.get("withdraw") is True}
