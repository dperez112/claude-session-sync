#!/usr/bin/env python3
"""claude-session-sync: pack and unpack Claude Code sessions for transfer
between devices, using a private Claude artifact (the "vault") as storage.

Standard library only. The agent moves files in and out of the artifact with
the claude-artifacts MCP tools; this script does everything that touches the
local disk:

  pack     bundle a session into a staging dir laid out like the vault
  unpack   verify, reassemble, rewrite paths and install a pulled session
  list     show the sessions in a vault index (sessions.json)
  local    show the sessions stored on this machine
  config   show or edit local settings (vault slug, deny and allow globs)

Every command prints a JSON result on stdout; human notes go to stderr.
"""

from __future__ import annotations

import argparse
import base64
import collections
import datetime as dt
import fnmatch
import gzip
import hashlib
import html
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

FORMAT_VERSION = 1
# read_file(paths=...) returns at most 4 MiB per call; keep each part (base64
# text) under it so one part always fits in one call.
PART_SIZE = int(3.5 * 1024 * 1024)

CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
PROJECTS = CLAUDE_HOME / "projects"
CONFIG_PATH = Path(
    os.environ.get(
        "CLAUDE_SESSION_SYNC_CONFIG",
        Path.home() / ".config" / "claude-session-sync" / "config.json",
    )
)
DEFAULT_CONFIG = {
    "vault_slug": None,
    # Sessions whose working directory matches one of these globs are not
    # pushed unless --allow-denied is given (e.g. work repos).
    "deny_cwd_globs": [],
    # When not empty, only sessions that worked in at least one folder matching
    # these globs are pushed (unless --allow-denied). Deny globs still win.
    "allow_cwd_globs": [],
    # Extra regexes to redact, on top of the built-in ones.
    "extra_redact_patterns": [],
}

# Built-in redaction patterns. Each match is replaced by [REDACTED:<name>].
REDACT_PATTERNS = [
    ("anthropic-key", r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    ("openai-key", r"sk-(?:proj-)?[A-Za-z0-9]{32,}"),
    ("github-token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),
    ("github-pat", r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    ("aws-access-key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("slack-token", r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b"),
    ("google-api-key", r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    ("stripe-key", r"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}\b"),
    ("jwt", r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    ("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    # Patterns with a group named "v" only replace that group.
    ("bearer", r"(?i)\bbearer\s+(?P<v>[A-Za-z0-9_\-\.=]{20,})"),
    ("azure-conn-key", r"(?i)AccountKey=(?P<v>[A-Za-z0-9+/=]{20,})"),
    ("sas-sig", r"(?i)[?&]sig=(?P<v>[A-Za-z0-9%+/=]{20,})"),
    (
        "assigned-secret",
        r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|client[_-]?secret)[\"']?\s*[:=]\s*[\"']?(?P<v>[^\s\"',;]{8,})",
    ),
]


def eprint(*a):
    print(*a, file=sys.stderr)


def out(obj):
    print(json.dumps(obj, indent=2))


def fail(msg, code=1):
    out({"ok": False, "error": msg})
    sys.exit(code)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def slug_for(path: str) -> str:
    """Claude Code's project-dir name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- config


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


def save_config(cfg: dict):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")


def cmd_config(a):
    cfg = load_config()
    changed = False
    if a.set_vault is not None:
        cfg["vault_slug"] = a.set_vault or None
        changed = True
    for key, adds, removes in (("deny_cwd_globs", a.add_deny, a.remove_deny),
                               ("allow_cwd_globs", a.add_allow, a.remove_allow)):
        for g in adds or []:
            g = os.path.expanduser(g)
            if g not in cfg[key]:
                cfg[key].append(g)
                changed = True
        for g in removes or []:
            g = os.path.expanduser(g)
            if g in cfg[key]:
                cfg[key].remove(g)
                changed = True
    if changed:
        save_config(cfg)
    out({"ok": True, "config_path": str(CONFIG_PATH), "config": cfg})


# ---------------------------------------------------------------- session lookup


def find_session(session_id: str | None) -> tuple[str, Path]:
    """Return (session_id, path to <id>.jsonl)."""
    if not PROJECTS.is_dir():
        fail(f"no Claude Code projects dir at {PROJECTS}")
    if session_id:
        if not re.fullmatch(r"[0-9a-fA-F-]{4,36}", session_id):
            fail(f"{session_id!r} is not a session ID (or the start of one)")
        hits = list(PROJECTS.glob(f"*/{session_id}.jsonl"))
        if not hits:
            # A short ID, like the first 8 characters `local` shows.
            hits = list(PROJECTS.glob(f"*/{session_id}*.jsonl"))
        ids = {h.stem for h in hits}
        if not ids:
            fail(f"session {session_id} not found under {PROJECTS}")
        if len(ids) > 1:
            fail(f"{session_id} matches several sessions ({', '.join(sorted(ids))}); use more characters")
        return hits[0].stem, hits[0]
    env_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if env_id:
        hits = list(PROJECTS.glob(f"*/{env_id}.jsonl"))
        if hits:
            return env_id, hits[0]
    # Fall back to the most recently written transcript for this directory.
    d = PROJECTS / slug_for(os.getcwd())
    cands = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not cands:
        fail("could not work out the current session; pass --session <id>")
    return cands[0].stem, cands[0]


def find_match(folders, globs):
    """First (folder, glob) where one of the folders matches one of the globs,
    or None. A glob covers the folder itself and everything below it."""
    for folder in folders:
        if not folder:
            continue
        for g in globs:
            g = os.path.expanduser(g)
            if fnmatch.fnmatch(folder, g) or fnmatch.fnmatch(folder + "/", g):
                return folder, g
    return None


def exclusion(folders, cfg) -> dict | None:
    """Why push should refuse a session that worked in these folders, or None.

    - "denied": any folder matches a deny glob (a session that starts in ~ and
      then works in an excluded repo is excluded too).
    - "not allowed": allow globs are set and no folder matches any of them.
    """
    folders = [f for f in folders if f]
    hit = find_match(folders, cfg["deny_cwd_globs"])
    if hit:
        return {"reason": "denied", "folder": hit[0], "glob": hit[1]}
    allow = cfg.get("allow_cwd_globs") or []
    if allow and not find_match(folders, allow):
        return {"reason": "not allowed", "allowed": [os.path.expanduser(g) for g in allow]}
    return None


def describe_exclusion(ex: dict) -> str:
    if ex["reason"] == "denied":
        return f"it worked in {ex['folder']}, which matches deny glob {ex['glob']!r}"
    return f"it never worked in a folder matching the allow globs {ex['allowed']!r}"


def scan_transcript(path: Path) -> dict:
    """Pull the original cwd, title, counts and time range out of a transcript."""
    cwds = collections.Counter()
    last_cwd = None
    title = custom = None
    first_prompt = None
    n_user = n_assistant = 0
    t_first = t_last = None
    git_branch = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d.get("cwd"), str):
                cwds[d["cwd"]] += 1  # Counter keeps first-seen order
                last_cwd = d["cwd"]
            ts = d.get("timestamp")
            if isinstance(ts, str):
                t_first = t_first or ts
                t_last = ts
            typ = d.get("type")
            if typ == "ai-title":
                title = d.get("title") or d.get("aiTitle") or title
            elif typ == "custom-title":
                custom = d.get("customTitle") or d.get("title") or custom
            elif typ == "user" and not d.get("isMeta") and not d.get("isSidechain"):
                # Tool results also arrive as "user" events; count only prompts.
                c = (d.get("message") or {}).get("content")
                text = None
                if isinstance(c, str):
                    text = c
                elif isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "text":
                            text = part.get("text")
                            break
                if text is not None and not text.startswith("<"):
                    n_user += 1
                    if first_prompt is None:
                        first_prompt = text
            elif typ == "assistant" and not d.get("isSidechain"):
                n_assistant += 1
            if isinstance(d.get("gitBranch"), str) and d["gitBranch"]:
                git_branch = d["gitBranch"]
    # Claude Code files a session under the folder it started in, and
    # `claude --resume` only finds it from there, even if the session later
    # moved. So the session's folder is the cwd whose slug is the project dir's
    # name; fall back to the first cwd seen if none matches.
    cwd = next((c for c in cwds if slug_for(c) == path.parent.name), None)
    if cwd is None and cwds:
        cwd = next(iter(cwds))
    return {
        "cwd": cwd,
        "last_cwd": last_cwd,
        "cwds": list(cwds),  # every folder the session worked in, first-seen order
        "title": custom or title,
        "first_prompt": (first_prompt or "")[:200],
        "user_messages": n_user,
        "assistant_messages": n_assistant,
        "started_at": t_first,
        "last_activity_at": t_last,
        "git_branch": git_branch,
    }


def git_info(cwd: str | None) -> dict:
    if not cwd or not Path(cwd).is_dir():
        return {}

    def g(*args):
        try:
            return subprocess.run(
                ["git", "-C", cwd, *args], capture_output=True, text=True, timeout=10
            ).stdout.strip() or None
        except Exception:
            return None

    top = g("rev-parse", "--show-toplevel")
    if not top:
        return {}
    return {
        "toplevel": top,
        "remote": g("config", "--get", "remote.origin.url"),
        "branch": g("rev-parse", "--abbrev-ref", "HEAD"),
        "commit": g("rev-parse", "HEAD"),
        "dirty": bool(g("status", "--porcelain")),
        # cwd relative to the repo root, so pull can map it into a local clone
        "subdir": os.path.relpath(cwd, top),
    }


# ---------------------------------------------------------------- string transforms


def walk_strings(obj, fn):
    """Apply fn to every string (values and keys) in a decoded JSON value."""
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [walk_strings(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {fn(k): walk_strings(v, fn) for k, v in obj.items()}
    return obj


def transform_file(path: Path, fn):
    """Rewrite strings in a .jsonl / .json / text file in place."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return  # binary: leave alone
    if path.suffix == ".jsonl":
        lines = []
        for line in text.splitlines(keepends=True):
            body = line.rstrip("\r\n")
            nl = line[len(body):]
            if not body.strip():
                lines.append(line)
                continue
            try:
                d = json.loads(body)
            except json.JSONDecodeError:
                lines.append(fn(body) + nl)
                continue
            nd = walk_strings(d, fn)
            # Keep the original bytes for lines nothing changed in.
            lines.append(line if nd == d else json.dumps(nd, ensure_ascii=False, separators=(",", ":")) + nl)
        new = "".join(lines)
    elif path.suffix == ".json":
        try:
            d = json.loads(text)
            nd = walk_strings(d, fn)
            new = text if nd == d else json.dumps(nd, ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            new = fn(text)
    else:
        new = fn(text)
    if new != text:
        path.write_text(new, encoding="utf-8")


class Redactor:
    def __init__(self, extra: list[str]):
        pats = REDACT_PATTERNS + [(f"custom-{i}", p) for i, p in enumerate(extra)]
        self.pats = [(n, re.compile(p)) for n, p in pats]
        self.hits = collections.Counter()

    def __call__(self, s: str) -> str:
        for name, rx in self.pats:
            tag = f"[REDACTED:{name}]"
            if "v" in rx.groupindex:
                def repl(m, tag=tag):
                    a, b = m.span("v")
                    return m.group(0)[: a - m.start()] + tag + m.group(0)[b - m.start():]
            else:
                repl = tag
            s, n = rx.subn(repl, s)
            if n:
                self.hits[name] += n
        return s


def make_path_rewriter(pairs: list[tuple[str, str]]):
    """Replace path prefixes, longest first, only at path boundaries."""
    pairs = sorted({(a, b) for a, b in pairs if a and a != b}, key=lambda p: -len(p[0]))
    if not pairs:
        return lambda s: s
    rx = re.compile(
        "|".join(f"(?:{re.escape(a)})(?![A-Za-z0-9_.\-])" for a, _ in pairs)
    )
    table = dict(pairs)

    def fn(s: str) -> str:
        return rx.sub(lambda m: table[m.group(0)], s)

    return fn


# ---------------------------------------------------------------- vault index


def load_index(p: str | None) -> dict:
    if p and Path(p).exists():
        idx = json.loads(Path(p).read_text())
        idx.setdefault("sessions", [])
        return idx
    return {"format": FORMAT_VERSION, "sessions": []}


def render_index_html(idx: dict) -> str:
    rows = []
    for s in sorted(idx["sessions"], key=lambda s: s.get("pushed_at", ""), reverse=True):
        rows.append(
            "<tr><td>{title}</td><td><code>{id}</code></td><td>{cwd}</td>"
            "<td>{host}</td><td>{pushed}</td><td>{msgs}</td><td>{size}</td></tr>".format(
                title=html.escape(s.get("title") or s.get("first_prompt") or "(untitled)"),
                id=html.escape(s["session_id"]),
                cwd=html.escape(s.get("cwd") or ""),
                host=html.escape(s.get("host") or ""),
                pushed=html.escape(s.get("pushed_at") or ""),
                msgs=s.get("user_messages", 0) + s.get("assistant_messages", 0),
                size=f"{(s.get('bundle_bytes') or 0) / 1024:.0f} KB",
            )
        )
    body = "\n".join(rows) or '<tr><td colspan="7">No sessions yet.</td></tr>'
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Claude Code session vault</title>
<style>
 :root {{ color-scheme: light dark; }}
 body {{ font: 14px/1.5 system-ui, sans-serif; margin: 2rem auto; max-width: 1100px; padding: 0 1rem; }}
 h1 {{ font-size: 1.4rem; margin-bottom: .25rem; }}
 p {{ opacity: .75; margin-top: 0; }}
 table {{ border-collapse: collapse; width: 100%; }}
 th, td {{ text-align: left; padding: .45rem .6rem; border-bottom: 1px solid color-mix(in srgb, currentColor 15%, transparent); vertical-align: top; }}
 th {{ font-weight: 600; font-size: .8rem; text-transform: uppercase; letter-spacing: .03em; opacity: .7; }}
 code {{ font-size: .8rem; }}
</style></head><body>
<h1>Claude Code session vault</h1>
<p>Sessions pushed with claude-session-sync. Pull one on another device with <code>/session-pull</code>. Bundles are gzipped and redacted, but treat them as private.</p>
<table><thead><tr><th>Title</th><th>Session</th><th>Directory</th><th>From</th><th>Pushed</th><th>Msgs</th><th>Bundle</th></tr></thead>
<tbody>
{body}
</tbody></table>
</body></html>
"""


# ---------------------------------------------------------------- pack


# publish_files limits: 256 files and 64 MiB per call. Leave headroom.
MAX_PUBLISH_FILES = 250
MAX_PUBLISH_BYTES = 60 * 1024 * 1024


def pack_one(sid: str, jsonl: Path, meta: dict, cwd: str, cfg: dict, a, staging: Path) -> dict:
    """Bundle one session into staging/s/<sid>/ and return its manifest."""
    proj_dir = jsonl.parent
    side_dir = proj_dir / sid
    work = Path(tempfile.mkdtemp(prefix="session-sync-work-"))
    try:
        # Copy the session into a scratch tree: <id>.jsonl and <id>/...
        root = work / "session"
        root.mkdir()
        shutil.copy2(jsonl, root / jsonl.name)
        if side_dir.is_dir():
            shutil.copytree(side_dir, root / sid, symlinks=False)
        redactor = None
        if not a.no_redact:
            redactor = Redactor(cfg.get("extra_redact_patterns", []))
            for p in root.rglob("*"):
                if p.is_file():
                    transform_file(p, redactor)

        # Deterministic tar.gz (sorted entries, zeroed mtimes/owners).
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for p in sorted(root.rglob("*")):
                    ti = tar.gettarinfo(str(p), arcname=str(p.relative_to(root)))
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = ""
                    ti.mtime = 0
                    if p.is_file():
                        with open(p, "rb") as f:
                            tar.addfile(ti, f)
                    else:
                        tar.addfile(ti)
        data = buf.getvalue()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    sdir = staging / "s" / sid
    if sdir.exists():
        shutil.rmtree(sdir)
    sdir.mkdir(parents=True)
    # The artifact server only serves a fixed set of file types (no archives),
    # so the gzipped tar is stored as base64 text in one or more .txt parts.
    b64 = base64.encodebytes(data)  # 76-char lines, newline-terminated
    lines = b64.splitlines(keepends=True)
    chunks, cur, size = [], [], 0
    for ln in lines:
        if size + len(ln) > PART_SIZE and cur:
            chunks.append(b"".join(cur))
            cur, size = [], 0
        cur.append(ln)
        size += len(ln)
    if cur:
        chunks.append(b"".join(cur))
    parts = []
    for i, chunk in enumerate(chunks, 1):
        name = "bundle.b64.txt" if len(chunks) == 1 else f"bundle.b64.part{i:03d}.txt"
        (sdir / name).write_bytes(chunk)
        parts.append({"name": name, "bytes": len(chunk), "sha256": hashlib.sha256(chunk).hexdigest()})

    manifest = {
        "format": FORMAT_VERSION,
        "session_id": sid,
        "title": meta["title"],
        "first_prompt": meta["first_prompt"],
        "cwd": cwd,
        "project_slug": proj_dir.name,
        "home": str(Path.home()),
        "claude_home": str(CLAUDE_HOME),
        "host": socket.gethostname().split(".")[0],
        "git": git_info(cwd),
        "git_branch_in_session": meta["git_branch"],
        "user_messages": meta["user_messages"],
        "assistant_messages": meta["assistant_messages"],
        "started_at": meta["started_at"],
        "last_activity_at": meta["last_activity_at"],
        "pushed_at": now_iso(),
        "redacted": not a.no_redact,
        "redactions": dict(redactor.hits) if redactor else {},
        "bundle_bytes": len(data),
        "bundle_sha256": hashlib.sha256(data).hexdigest(),
        "raw_bytes": jsonl.stat().st_size,
        "parts": parts,
    }
    (sdir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def cmd_pack(a):
    cfg = load_config()
    wanted = a.session or [None]  # None: the current session

    # Resolve every session first, so a typo fails before any work.
    picked, skipped, seen = [], [], set()
    for want in wanted:
        sid, jsonl = find_session(want)
        if sid in seen:
            continue
        seen.add(sid)
        meta = scan_transcript(jsonl)
        cwd = meta["cwd"] or a.cwd
        if not cwd:
            fail(f"could not find the working directory of session {sid}; pass --cwd")
        ex = exclusion([cwd, *meta["cwds"]], cfg)
        if ex and not a.allow_denied:
            skipped.append({"session_id": sid, "title": meta["title"], "excluded": ex,
                            "why": describe_exclusion(ex)})
            continue
        if ex:
            eprint(f"warning: session {sid} is excluded ({describe_exclusion(ex)}); pushing anyway")
        picked.append((sid, jsonl, meta, cwd))

    if not picked:
        if len(skipped) == 1:
            fail(f"session is excluded: {skipped[0]['why']}; pass --allow-denied to push it anyway")
        out({"ok": False, "error": "every session is excluded; pass --allow-denied to push them anyway",
             "skipped": skipped})
        sys.exit(1)

    staging = Path(a.out or tempfile.mkdtemp(prefix="session-sync-push-"))
    staging.mkdir(parents=True, exist_ok=True)
    idx = load_index(a.index)
    before = {s.get("session_id"): s for s in idx["sessions"]}

    manifests = [pack_one(sid, jsonl, meta, cwd, cfg, a, staging) for sid, jsonl, meta, cwd in picked]

    # Merge into the vault index.
    entry_keys = [
        "session_id", "title", "first_prompt", "cwd", "host", "pushed_at",
        "last_activity_at", "user_messages", "assistant_messages", "bundle_bytes",
    ]
    new_ids = {m["session_id"] for m in manifests}
    entries = []
    for m in manifests:
        entry = {k: m[k] for k in entry_keys}
        entry["git_remote"] = m["git"].get("remote")
        entry["parts"] = [p["name"] for p in m["parts"]]
        entries.append(entry)
    idx["sessions"] = [s for s in idx["sessions"] if s.get("session_id") not in new_ids] + entries
    idx["format"] = FORMAT_VERSION
    idx["updated_at"] = now_iso()
    (staging / "sessions.json").write_text(json.dumps(idx, indent=2) + "\n")
    (staging / "index.html").write_text(render_index_html(idx))

    files = [
        {"as": "index.html", "path": str(staging / "index.html")},
        {"as": "sessions.json", "path": str(staging / "sessions.json")},
    ]
    stale, checksums, redactions = [], {}, collections.Counter()
    for m in manifests:
        sid, sdir = m["session_id"], staging / "s" / m["session_id"]
        files.append({"as": f"s/{sid}/manifest.json", "path": str(sdir / "manifest.json")})
        files += [{"as": f"s/{sid}/{p['name']}", "path": str(sdir / p["name"])} for p in m["parts"]]
        checksums.update({f"s/{sid}/{p['name']}": p["sha256"] for p in m["parts"]})
        redactions.update(m["redactions"])
        # Old parts of this session that the new push no longer has: from the
        # index, plus --previous-parts when pushing a single session.
        old = set((before.get(sid) or {}).get("parts") or [])
        if a.previous_parts and len(manifests) == 1:
            old |= set(a.previous_parts)
        keep = {p["name"] for p in m["parts"]}
        stale += [f"s/{sid}/{n}" for n in sorted(old - keep)]

    total = sum(Path(f["path"]).stat().st_size for f in files)
    if len(files) > MAX_PUBLISH_FILES or total > MAX_PUBLISH_BYTES:
        fail(f"{len(manifests)} sessions make {len(files)} files, {human_size(total)}: more than one "
             "publish_files call takes; push fewer sessions at once")

    sessions = [{
        "session_id": m["session_id"],
        "title": m["title"],
        "cwd": m["cwd"],
        "raw_bytes": m["raw_bytes"],
        "bundle_bytes": m["bundle_bytes"],
        "parts": len(m["parts"]),
        "redactions": m["redactions"],
    } for m in manifests]
    res = {
        "ok": True,
        "sessions": sessions,
        "skipped": skipped,  # excluded by the deny or allow globs
        "staging": str(staging),
        "redactions": dict(redactions),
        "publish_files": files,
        "remove": stale,
        # Compare with list_files' sha256 after publishing.
        "checksums": checksums,
    }
    if len(sessions) == 1:
        res.update({k: sessions[0][k] for k in ("session_id", "title", "cwd", "raw_bytes", "bundle_bytes", "parts")})
    out(res)


# ---------------------------------------------------------------- list


def cmd_list(a):
    idx = load_index(a.index)
    rows = sorted(idx["sessions"], key=lambda s: s.get("pushed_at", ""), reverse=True)
    out({"ok": True, "count": len(rows), "sessions": rows})


# ---------------------------------------------------------------- local


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def cmd_local(a):
    """List the sessions stored on this machine, newest first."""
    if not PROJECTS.is_dir():
        fail(f"no Claude Code projects dir at {PROJECTS}")
    vault = {s["session_id"]: s for s in load_index(a.index)["sessions"]} if a.index else None
    current = os.environ.get("CLAUDE_CODE_SESSION_ID")
    here = os.path.abspath(a.cwd) if a.cwd else None
    cfg = load_config()

    rows = []
    for jsonl in PROJECTS.glob("*/*.jsonl"):
        meta = scan_transcript(jsonl)
        if not a.all and meta["user_messages"] == 0:
            continue  # empty or tool-only sessions
        cwd = meta["cwd"]
        if here and cwd != here and not (a.below and cwd and cwd.startswith(here + os.sep)):
            continue
        side = jsonl.parent / jsonl.stem
        size = jsonl.stat().st_size + (
            sum(p.stat().st_size for p in side.rglob("*") if p.is_file()) if side.is_dir() else 0
        )
        row = {
            "session_id": jsonl.stem,
            "title": meta["title"] or meta["first_prompt"][:80] or "(untitled)",
            "cwd": cwd,
            "cwd_exists": bool(cwd) and Path(cwd).is_dir(),
            # set only when the session moved; resume still needs "cwd"
            "last_cwd": meta["last_cwd"] if meta["last_cwd"] != cwd else None,
            "started_at": meta["started_at"],
            "last_activity_at": meta["last_activity_at"],
            "user_messages": meta["user_messages"],
            "assistant_messages": meta["assistant_messages"],
            "bytes": size,
            "size": human_size(size),
            "current": jsonl.stem == current,
        }
        ex = exclusion([cwd, *meta["cwds"]], cfg)
        if ex:
            row["excluded"] = ex  # push refuses it without --allow-denied
        if vault is not None:
            v = vault.get(jsonl.stem)
            if not v:
                row["vault"] = "not pushed"
            elif (v.get("last_activity_at") or "") >= (meta["last_activity_at"] or ""):
                row["vault"] = "up to date"
            else:
                row["vault"] = "outdated"
            if v:
                row["vault_pushed_at"] = v.get("pushed_at")
        rows.append(row)

    rows.sort(key=lambda r: r["last_activity_at"] or "", reverse=True)
    total = len(rows)
    if a.limit:
        rows = rows[: a.limit]
    res = {"ok": True, "count": total, "shown": len(rows), "sessions": rows}
    if vault is not None:
        local_ids = {r["session_id"] for r in rows}
        res["vault_only"] = [
            {k: s.get(k) for k in ("session_id", "title", "cwd", "host", "pushed_at")}
            for s in vault.values() if s["session_id"] not in local_ids
        ] if not a.limit and not here else None
    out(res)


# ---------------------------------------------------------------- unpack


def guess_local_cwd(manifest: dict) -> tuple[str | None, str]:
    """Best guess for where this session should live on this machine."""
    cwd = manifest["cwd"]
    if Path(cwd).is_dir():
        return cwd, "same path exists here"
    old_home, new_home = manifest.get("home"), str(Path.home())
    if old_home and (cwd == old_home or cwd.startswith(old_home + "/")):
        cand = new_home + cwd[len(old_home):]
        if Path(cand).is_dir():
            return cand, "same path relative to home"
    return None, "no matching directory found; pass --target-cwd"


def cmd_unpack(a):
    manifest = json.loads(Path(a.manifest).read_text())
    if manifest.get("format", 0) > FORMAT_VERSION:
        fail(f"manifest format {manifest['format']} is newer than this script supports ({FORMAT_VERSION})")
    sid = manifest["session_id"]

    # Map the downloaded files to part names: either explicit --part NAME=PATH,
    # or positional paths in part order, or a directory holding the parts.
    expected = [p["name"] for p in manifest["parts"]]
    paths: dict[str, Path] = {}
    for spec in a.part or []:
        if "=" in spec:
            n, p = spec.split("=", 1)
            paths[n] = Path(p)
        else:
            paths[expected[len(paths)]] = Path(spec)
    if a.parts_dir:
        for n in expected:
            paths.setdefault(n, Path(a.parts_dir) / n)
    missing = [n for n in expected if n not in paths or not paths[n].is_file()]
    if missing:
        fail(f"missing bundle parts: {missing}")

    # Verify each part, then the whole bundle.
    b64 = bytearray()
    for p in manifest["parts"]:
        got = sha256_file(paths[p["name"]])
        if got != p["sha256"]:
            fail(f"checksum mismatch for {p['name']}: got {got}, want {p['sha256']}")
        b64 += paths[p["name"]].read_bytes()
    try:
        blob = base64.decodebytes(bytes(b64))
    except Exception as e:
        fail(f"could not decode bundle: {e}")
    if hashlib.sha256(blob).hexdigest() != manifest["bundle_sha256"]:
        fail("checksum mismatch for the reassembled bundle")

    if a.target_cwd:
        target_cwd, why = os.path.abspath(os.path.expanduser(a.target_cwd)), "given with --target-cwd"
    else:
        target_cwd, why = guess_local_cwd(manifest)
    if not target_cwd:
        out({
            "ok": False,
            "error": "need_target_cwd",
            "message": why,
            "original_cwd": manifest["cwd"],
            "git": manifest.get("git", {}),
        })
        sys.exit(2)
    if not Path(target_cwd).is_dir() and not a.create_cwd:
        fail(f"target cwd {target_cwd} does not exist (pass --create-cwd to make it)")

    new_slug = slug_for(target_cwd)
    dest = PROJECTS / new_slug
    if (dest / f"{sid}.jsonl").exists() and not a.force:
        out({
            "ok": False,
            "error": "exists",
            "message": f"session {sid} already exists at {dest}; pass --force to overwrite",
            "path": str(dest / f"{sid}.jsonl"),
        })
        sys.exit(3)

    work = Path(tempfile.mkdtemp(prefix="session-sync-pull-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(bytes(blob)), mode="r:gz") as tar:
            for m in tar.getmembers():
                # Refuse anything that is not a plain file/dir inside the bundle.
                if not (m.isfile() or m.isdir()):
                    fail(f"unexpected entry type in bundle: {m.name}")
                target = (work / m.name).resolve()
                if not str(target).startswith(str(work.resolve()) + os.sep):
                    fail(f"unsafe path in bundle: {m.name}")
            tar.extractall(work)

        # Rewrite paths: old cwd -> new cwd, old project dir -> new project dir,
        # old home -> new home.
        pairs = [
            (manifest["cwd"], target_cwd),
            (str(Path(manifest["claude_home"]) / "projects" / manifest["project_slug"]), str(dest)),
            (manifest["claude_home"], str(CLAUDE_HOME)),
            (manifest["home"], str(Path.home())),
        ]
        rewrite = make_path_rewriter(pairs)
        n_files = 0
        for p in work.rglob("*"):
            if p.is_file():
                transform_file(p, rewrite)
                n_files += 1

        if a.create_cwd:
            Path(target_cwd).mkdir(parents=True, exist_ok=True)
        dest.mkdir(parents=True, exist_ok=True)
        if a.force:
            if (dest / sid).is_dir():
                shutil.rmtree(dest / sid)
        shutil.move(str(work / f"{sid}.jsonl"), dest / f"{sid}.jsonl")
        if (work / sid).is_dir():
            shutil.move(str(work / sid), dest / sid)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    git = manifest.get("git") or {}
    warnings = []
    if git.get("remote"):
        local = git_info(target_cwd)
        if not local:
            warnings.append(f"{target_cwd} is not a git checkout; the session was in {git['remote']}")
        else:
            if local.get("remote") != git["remote"]:
                warnings.append(f"remote differs: here {local.get('remote')}, session {git['remote']}")
            if git.get("commit") and local.get("commit") != git["commit"]:
                warnings.append(
                    f"checkout is at {str(local.get('commit'))[:10]} on {local.get('branch')}, "
                    f"session was at {git['commit'][:10]} on {git.get('branch')}"
                    + (" with uncommitted changes" if git.get("dirty") else "")
                )
    out({
        "ok": True,
        "session_id": sid,
        "title": manifest.get("title"),
        "installed_to": str(dest / f"{sid}.jsonl"),
        "target_cwd": target_cwd,
        "target_cwd_reason": why,
        "files_rewritten": n_files,
        "warnings": warnings,
        "resume_command": f"cd {shlex.quote(target_cwd)} && claude --resume {sid}",
    })


# ---------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(prog="sessionsync", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pack", help="bundle a session for the vault")
    p.add_argument("--session", nargs="+", metavar="ID",
                   help="session ids, or unique starts of them like the 8-character short ids "
                        "`local` shows (default: the current session)")
    p.add_argument("--cwd", help="working directory, if the transcript has none")
    p.add_argument("--index", help="the vault's current sessions.json, to merge into")
    p.add_argument("--previous-parts", nargs="*",
                   help="part names this session had in the vault before (one session only; "
                        "otherwise taken from --index)")
    p.add_argument("--out", help="staging dir (default: a new temp dir)")
    p.add_argument("--no-redact", action="store_true", help="skip secret redaction")
    p.add_argument("--allow-denied", action="store_true", help="push even if the session is excluded by the deny or allow globs")
    p.set_defaults(fn=cmd_pack)

    p = sub.add_parser("unpack", help="install a session pulled from the vault")
    p.add_argument("--manifest", required=True)
    p.add_argument("--part", action="append", help="NAME=PATH, or PATH in part order (repeatable)")
    p.add_argument("--parts-dir", help="directory holding the parts under their own names")
    p.add_argument("--target-cwd", help="local directory to attach the session to")
    p.add_argument("--create-cwd", action="store_true")
    p.add_argument("--force", action="store_true", help="overwrite an existing copy")
    p.set_defaults(fn=cmd_unpack)

    p = sub.add_parser("list", help="list sessions in a vault index")
    p.add_argument("--index", required=True)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("local", help="list sessions stored on this machine")
    p.add_argument("--index", help="the vault's sessions.json, to show what is pushed")
    p.add_argument("--cwd", help="only sessions from this directory")
    p.add_argument("--below", action="store_true", help="with --cwd, include subdirectories")
    p.add_argument("--limit", type=int, help="show at most N sessions")
    p.add_argument("--all", action="store_true", help="include sessions with no prompts")
    p.set_defaults(fn=cmd_local)

    p = sub.add_parser("config", help="show or change local settings")
    p.add_argument("--set-vault", metavar="SLUG", help="artifact slug of the vault ('' to clear)")
    p.add_argument("--add-deny", action="append", metavar="GLOB")
    p.add_argument("--remove-deny", action="append", metavar="GLOB")
    p.add_argument("--add-allow", action="append", metavar="GLOB")
    p.add_argument("--remove-allow", action="append", metavar="GLOB")
    p.set_defaults(fn=cmd_config)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
