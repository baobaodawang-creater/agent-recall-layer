#!/usr/bin/env python3
"""Verbatim session archive for Claude Code transcripts.

Extracts the plain user <-> assistant dialogue from a Claude Code session
transcript (JSONL) and writes it as Markdown volumes:

  - one session -> one or more volumes, split on turn boundaries at ~120 KB
  - file name  <first-day>_<sid8>.md, then _p02, _p03 ...
  - an 8-hex short-id collision falls back to the shortest unique longer prefix
  - <archive_dir>/INDEX.md is rebuilt after every write (newest first)

Safety:
  - sub-agent / workflow transcripts and empty sessions are skipped
  - --scan-backfill skips sources written in the last 5 minutes and is single-instance (flock)
  - an existing archive is only refreshed when the source has MORE user turns,
    so a compacted (shorter) transcript never overwrites a fuller archive
  - hook errors go to <archive_dir>/_capture_errors.log and never interrupt the session
  - no LLM, no network, standard library only

Usage:
  python -m agent_recall.capture                  # newest main session under claude_projects_dir
  python -m agent_recall.capture <session.jsonl>  # a specific transcript
  python -m agent_recall.capture --hook           # Stop hook: reads transcript_path from stdin
  python -m agent_recall.capture --scan-backfill [--dry]   # SessionStart: refresh missing / lagging archives
"""
import fcntl
import glob
import json
import os
import re
import sys
import time
from datetime import datetime

from .config import CONFIG

ARCHIVE_DIR = str(CONFIG['archive_dir'])
OUTDIR = str(CONFIG['sessions_dir'])
TOTAL_INDEX = os.path.join(ARCHIVE_DIR, 'INDEX.md')
ERROR_LOG = os.path.join(ARCHIVE_DIR, '_capture_errors.log')
USER = CONFIG['user_label']
ASSISTANT = CONFIG['assistant_label']
MAX_BYTES = 120_000  # per-volume cap, split on turn boundaries
# Optional INDEX labels: {"label": {"keywords": [...], "min_hits": 2}}. Labels never route files.
INDEX_TAGS = CONFIG['index_tags']

# Claude Code injects a pseudo user block when the user interrupts a turn.
# It is not something the user said; drop blocks that consist only of that marker.
INTERRUPT_RE = re.compile(r"^\[Request interrupted by user[^\]]*\]$")
NOISE_TAGS = ["system-reminder", "local-command-caveat", "local-command-stdout",
              "local-command-stderr", "command-name", "command-message", "command-args",
              "task-notification"]
USER_HEAD_RE = re.compile(r"^### " + re.escape(USER) + r"$", re.MULTILINE)


def find_main_session():
    base = str(CONFIG['claude_projects_dir'])
    cands = [p for p in glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True)
             if "/subagents/" not in p and "/workflows/" not in p]
    return max(cands, key=os.path.getmtime) if cands else None


def strip_noise(t):
    if not t:
        return ""
    for tag in NOISE_TAGS:
        t = re.sub(rf"<{tag}>.*?</{tag}>", "", t, flags=re.DOTALL)
    return t.strip()


def _atomic_write(path, text):
    """Same-directory temp file + os.replace, so concurrent readers never see half a file.
    The pid suffix lets a backfill and a Stop hook rebuild INDEX at the same time safely."""
    tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def parse_session(path):
    """Return (turns, first_date). turns = [(who, text)] with noise removed."""
    turns, first_ts = [], None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            typ = ev.get("type")
            if typ not in ("user", "assistant"):
                continue
            if ev.get("isSidechain") or ev.get("isMeta"):
                continue
            if first_ts is None and ev.get("timestamp"):
                first_ts = ev["timestamp"]
            content = (ev.get("message") or {}).get("content")
            parts = []
            if isinstance(content, str):
                if not INTERRUPT_RE.match(content.strip()):
                    parts.append(content)
            elif isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        tx = b.get("text", "")
                        if INTERRUPT_RE.match(tx.strip()):
                            continue
                        parts.append(tx)
                    elif bt == "image":
                        parts.append("[image]")
                    # tool_use / tool_result / thinking are skipped
            text = strip_noise("\n".join(p for p in parts if p))
            if not text:
                continue
            turns.append((USER if typ == "user" else ASSISTANT, text))
    return turns, _local_date(first_ts)


def _local_date(ts):
    """ISO timestamp (UTC) -> local date string."""
    if not ts:
        return "0000-00-00"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d")
    except Exception:
        return ts[:10]


def session_files(short, outdir=None):
    """All volumes of a session: the 8-hex short, its _pNN parts, and longer collision prefixes."""
    outdir = outdir or OUTDIR
    pats = [f"*_{short}.md", f"*_{short}_p[0-9][0-9].md", f"*_{short}[0-9a-f]*.md"]
    out = set()
    for pat in pats:
        out.update(glob.glob(os.path.join(outdir, pat)))
    return sorted(out)


def _head_uuid(path):
    """Full uuid from the first 3 header lines, or None."""
    try:
        with open(path, encoding="utf-8") as f:
            head = "".join(f.readline() for _ in range(3))
    except Exception:
        return None
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", head)
    return m.group(1) if m else None


def _effective_short(sid, short, outdir):
    """Never overwrite another session that shares the 8-hex prefix: if a volume with the
    same short but a different uuid exists, use the shortest hex prefix that disambiguates.
    Deterministic and idempotent; returns the 8-hex short when there is no collision."""
    foreign = []
    for p in session_files(short, outdir):
        uid = _head_uuid(p)
        if uid is not None and uid != sid:
            foreign.append(uid)
    if not foreign:
        return short
    sid_hex = sid.replace("-", "")
    fh = [u.replace("-", "") for u in foreign]
    for L in range(9, len(sid_hex) + 1):
        cand = sid_hex[:L]
        if all(h[:L] != cand for h in fh):
            _log_err(f"sid8 collision: prefix {short} used by {foreign}; session {sid} uses {cand}")
            return cand
    return sid_hex


def render_parts(turns, date, short, src):
    """Split on turn boundaries; return [(filename, content)]."""
    head = (f"# Claude Code session · {date} · {short}\n"
            f"> Verbatim dialogue (tool calls, thinking and system notices removed). Source jsonl: {src}\n")
    chunks, cur, cur_len = [], [], 0
    for who, text in turns:
        block = f"### {who}\n{text}\n\n"
        blen = len(block.encode("utf-8"))
        if cur and cur_len + blen > MAX_BYTES:
            chunks.append(cur)
            cur, cur_len = [], 0
        cur.append(block)
        cur_len += blen
    if cur:
        chunks.append(cur)
    total = len(chunks)
    out = []
    for i, blocks in enumerate(chunks, 1):
        name = f"{date}_{short}.md" if i == 1 else f"{date}_{short}_p{i:02d}.md"
        vol = f"> Volume {i}/{total}\n\n" if total > 1 else "\n"
        out.append((name, head + vol + "".join(blocks)))
    return out


# INDEX snippet: skip leading image / interrupt placeholders, take the first real text.
_SNIPPET_PREFIX = re.compile(r"^(?:\s|\[image\]|\[Image #\d+\]|\[Request interrupted by user[^\]]*\])+")


def _clean_snippet(text, n=60):
    t = _SNIPPET_PREFIX.sub("", text)
    t = " ".join(t.split())
    if not t:
        t = " ".join(text.split())
    return t[:n] + ("…" if len(t) > n else "")


def rebuild_index(outdir=None):
    """Rebuild INDEX.md: one line per session, newest first. Labels are hints only."""
    outdir = outdir or OUTDIR
    sessions = {}
    for p in sorted(glob.glob(os.path.join(outdir, "????-??-??_*.md"))):
        base = os.path.basename(p)[:-3]
        # {8,}: normally 8 hex; longer prefixes appear after a collision.
        m = re.match(r"(\d{4}-\d{2}-\d{2})_([0-9a-f]{8,})(_p(\d{2}))?$", base)
        if not m:
            continue
        date, short, part = m.group(1), m.group(2), int(m.group(4) or 1)
        s = sessions.setdefault(short, {"date": date, "parts": 0, "first": None, "files": []})
        s["parts"] = max(s["parts"], part)
        s["files"].append(p)  # grouped by the exact parsed short, never re-globbed
        if part == 1:
            s["first"] = p
    lines = ["# Session archive index",
             "> Rebuilt automatically by capture.py; manual edits are overwritten. Newest first.", ""]
    for short, s in sorted(sessions.items(), key=lambda kv: (kv[1]["date"], kv[0]), reverse=True):
        snippet, n_turns, texts = "(no summary)", 0, []
        for p in sorted(s["files"]):
            try:
                with open(p, encoding="utf-8") as f:
                    txt = f.read()
                texts.append(txt)
                # count rendered turn headers only, not "### User" quoted inside a message
                n_turns += len(USER_HEAD_RE.findall(txt))
                if p == s["first"]:
                    m2 = re.search(r"^### " + re.escape(USER) + r"\n(.*?)(?=\n### |\Z)", txt, re.DOTALL | re.MULTILINE)
                    if m2:
                        snippet = _clean_snippet(m2.group(1))
            except Exception:
                pass
        blob = "\n".join(texts)
        labels = [f"[{name}]" for name, rule in INDEX_TAGS.items()
                  if sum(1 for kw in rule.get("keywords", []) if kw in blob) >= int(rule.get("min_hits", 2))]
        suffix = f" · {' '.join(labels)}" if labels else ""
        lines.append(f"- {s['date']} · `{short}` · {snippet} · {s['parts']} vol · {n_turns} user turns{suffix}")
    os.makedirs(os.path.dirname(TOTAL_INDEX), exist_ok=True)
    _atomic_write(TOTAL_INDEX, "\n".join(lines) + "\n")


def capture(path, quiet=False, outdir=None):
    sid = os.path.basename(path)[:-6]
    short = sid[:8]
    turns, date = parse_session(path)
    if not turns:
        if not quiet:
            print("WARN: session has no dialogue to archive")
        return
    outdir = outdir or OUTDIR
    os.makedirs(outdir, exist_ok=True)
    eshort = _effective_short(sid, short, outdir)
    # Remove this session's old volumes (including ones with an older date prefix) and rewrite.
    # Guard: a volume whose header carries a different full uuid (prefix collision) is never touched.
    old_files = session_files(eshort, outdir)
    parts = render_parts(turns, date, eshort, path)
    expected = {os.path.join(outdir, name) for name, _ in parts}
    for name, content in parts:
        _atomic_write(os.path.join(outdir, name), content)
    for old in old_files:
        uid = _head_uuid(old)
        if uid is not None and uid != sid:
            continue
        if old not in expected:
            os.remove(old)
    rebuild_index(outdir)
    if not quiet:
        kb = sum(len(c.encode("utf-8")) for _, c in parts) // 1024
        print(f"OK: {len(turns)} turns -> {len(parts)} volume(s) ({kb} KB) · {outdir}/{parts[0][0]}")


def _log_err(e):
    """One timestamped line per failure / early exit. Never raises."""
    try:
        ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        msg = f"{type(e).__name__}: {e}" if isinstance(e, Exception) else str(e)
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"{ts} {msg}\n")
    except Exception:
        pass


def hook_mode():
    """Stop hook entry point: silent, never interrupts the session."""
    try:
        payload = json.load(sys.stdin)
        path = payload.get("transcript_path")
        if not path:
            _log_err("hook skip: payload has no transcript_path")
            return
        if not os.path.exists(path):
            _log_err(f"hook skip: transcript not found: {path}")
            return
        if "/subagents/" in path or "/workflows/" in path:
            return  # sub-agent / workflow transcripts are skipped by design
        capture(path, quiet=True)
    except Exception as e:
        _log_err(e)


# ---------------------------------------------------------------------------
# SessionStart backfill: a session that crashed or was killed never gets a clean
# Stop, so its tail would never be archived. On the next SessionStart, refresh
# archives that are missing or behind their source.
# ---------------------------------------------------------------------------

BACKFILL_DAYS = 30    # only sources modified in the last N days
LIVE_WINDOW_MIN = 5   # a source written in the last M minutes may be live: leave it to its own Stop hook


def _archive_files_for(sid, short, outdir):
    return [p for p in session_files(short, outdir) if _head_uuid(p) == sid]


def _file_user_count(path):
    try:
        with open(path, encoding="utf-8") as f:
            return len(USER_HEAD_RE.findall(f.read()))
    except Exception:
        return 0


def _backfill_one(path, src_mtime, dry=False):
    """Classify one source as fresh / lagging / missing and refresh only the last two.
    A tracked archive is refreshed only when the source has more user turns than the
    archive, so a compacted transcript never shrinks a fuller archive."""
    sid = os.path.basename(path)[:-6]
    short = sid[:8]
    current = _archive_files_for(sid, short, OUTDIR)
    if current:
        arch_mtime = max(os.path.getmtime(p) for p in current)
        if src_mtime <= arch_mtime:
            return "skip-fresh"
        turns, _ = parse_session(path)
        src_n = sum(1 for who, _ in turns if who == USER)
        arch_n = sum(_file_user_count(p) for p in current)
        if src_n > arch_n:
            if not dry:
                capture(path, quiet=True)
            return "archive-lag"
        return "skip-archive-fuller"
    turns, _ = parse_session(path)
    if not turns:
        return "skip-empty"
    if not dry:
        capture(path, quiet=True)
    return "fresh-archive"


def scan_backfill(days=BACKFILL_DAYS, live_window_min=LIVE_WINDOW_MIN, dry=False, projects_dir=None):
    """Single-instance (flock) background backfill. Returns action counts."""
    base = projects_dir or str(CONFIG['claude_projects_dir'])
    counts = {}
    try:
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        lockf = open(os.path.join(ARCHIVE_DIR, ".backfill.lock"), "w")
        try:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lockf.close()
            return {"skip-locked": 1}
        try:
            now = time.time()
            old_floor = now - days * 86400
            live_floor = now - live_window_min * 60
            cands = [p for p in glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True)
                     if "/subagents/" not in p and "/workflows/" not in p]
            for path in cands:
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                if mtime < old_floor:
                    counts["skip-old"] = counts.get("skip-old", 0) + 1
                    continue
                if mtime > live_floor:
                    counts["skip-live"] = counts.get("skip-live", 0) + 1
                    continue
                try:
                    tag = _backfill_one(path, mtime, dry=dry)
                except Exception as e:
                    _log_err(f"backfill {os.path.basename(path)}: {type(e).__name__}: {e}")
                    tag = "error"
                counts[tag] = counts.get(tag, 0) + 1
        finally:
            fcntl.flock(lockf, fcntl.LOCK_UN)
            lockf.close()
    except Exception as e:
        _log_err(f"scan_backfill: {type(e).__name__}: {e}")
    n_done = sum(v for k, v in counts.items() if k in ("fresh-archive", "archive-lag"))
    if n_done and not dry:
        _log_err("scan_backfill refreshed " + str(n_done) + ": " +
                 ", ".join(f"{k}={v}" for k, v in sorted(counts.items()) if v))
    return counts


def main():
    if "--hook" in sys.argv:
        hook_mode()
        return
    if "--scan-backfill" in sys.argv:
        dry = "--dry" in sys.argv
        counts = scan_backfill(dry=dry)
        if dry or sys.stdout.isatty():
            print("scan_backfill" + (" [DRY]" if dry else "") + ": " +
                  (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) if counts else "no candidates"))
        return
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = args[0] if args else find_main_session()
    if not path or not os.path.exists(path):
        print("ERROR: no session jsonl found")
        sys.exit(1)
    capture(path)


if __name__ == "__main__":
    main()
