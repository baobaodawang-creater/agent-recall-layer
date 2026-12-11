#!/usr/bin/env python3
"""Recall layer · indexer (fully local, nothing leaves the machine).

Splits archive volumes and curated notes into turn-sized chunks, normalises
Traditional -> Simplified Chinese, segments with jieba and writes SQLite FTS5.
Incremental: a file is re-chunked only when its mtime or size changed.

Usage:
  python -m agent_recall.build_index            # incremental
  python -m agent_recall.build_index --full     # full rebuild
  python -m agent_recall.build_index --stats    # counts only
"""
import fcntl
import glob
import os
import re
import sqlite3
import sys
import textwrap
import time
import uuid

from .config import CONFIG
from .privacy import forbidden, safe_path

DB = str(CONFIG['cache_dir'] / 'index.sqlite')

# (label, glob). Label "memory" marks curated notes; everything else is treated as dialogue.
SOURCES = CONFIG['sources']
# File names never indexed (index pages, backups, sidecars).
SKIP_NAME = re.compile(r"(^INDEX\.md|^MEMORY\.md|^README\.md|\.bak|_sidecar\.md$)")

# Line ranges that must never be recalled: (file name, first line, last line); last None = to EOF.
# Loaded from config "exclude_ranges".
EXCLUDE_RANGES = CONFIG['exclude_ranges']

MAX_CHUNK = 1200  # max raw characters per chunk
TURN_RE = re.compile(r"^### (" + "|".join(re.escape(s) for s in CONFIG['speakers']) + r")\s*$")
POLICY = 'v1'

_cc = None


def norm(text):
    """Traditional -> Simplified + lower case. Index and query must use the same function."""
    global _cc
    if _cc is None:
        from opencc import OpenCC
        _cc = OpenCC("t2s")
    return _cc.convert(text).lower()


_jieba = None
TOKEN_OK = re.compile(r"[0-9a-z一-鿿]")


def seg(text):
    global _jieba
    if _jieba is None:
        import logging
        import jieba
        jieba.setLogLevel(logging.WARNING)
        try:  # keep jieba's dictionary cache next to the index instead of the system temp dir
            os.makedirs(CONFIG['cache_dir'], exist_ok=True)
            jieba.dt.tmp_dir = str(CONFIG['cache_dir'])
        except OSError:
            pass
        _jieba = jieba
    # HMM=False: do not let jieba invent new words (it glues junk across word boundaries).
    # Out-of-dictionary names are split into single characters on both sides consistently;
    # the recall hook re-joins adjacent single characters into phrases.
    return [t for t in _jieba.lcut(norm(text), HMM=False) if TOKEN_OK.search(t)]


def excluded(fname, line):
    for name, a, b in EXCLUDE_RANGES:
        if fname == name and line >= a and (b is None or line <= b):
            return True
    return False


def chunks_of(path, label):
    """Turn-aware chunks with exact source line numbers and exclusion boundaries."""
    fname = os.path.basename(path)
    with open(path, encoding="utf-8", errors="replace") as handle:
        lines = list(enumerate(handle.read().splitlines(), 1))
    role = "memory" if label == "memory" else "note"
    result, turn = [], []

    def flush():
        if not turn or forbidden("\n".join(text for _, text in turn)):
            return
        buf, start = "", turn[0][0]
        for number, text in turn:
            if not buf:
                start = number
            segments = textwrap.wrap(text, MAX_CHUNK, break_on_hyphens=False,
                                     replace_whitespace=False, drop_whitespace=False) or ['']
            for segment in segments:
                if buf and len(buf) + len(segment) + 1 > MAX_CHUNK:
                    if len(buf.strip()) >= 12:
                        result.append((start, role, buf.strip()))
                    buf, start = "", number
                buf += segment + "\n"
        if len(buf.strip()) >= 12:
            result.append((start, role, buf.strip()))

    for number, text in lines:
        if excluded(fname, number):
            flush()
            turn = []
            continue
        match = TURN_RE.match(text)
        if match:
            flush()
            role, turn = match.group(1), []
        else:
            turn.append((number, text))
    flush()
    return result


def connect():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=15)  # another process is writing: wait, do not fail
    c.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, label TEXT, mtime REAL, size INTEGER);
    CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT, label TEXT, line INTEGER, role TEXT, raw TEXT);
    CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
    CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(tokens, tokenize='unicode61 remove_diacritics 0');
    CREATE VIRTUAL TABLE IF NOT EXISTS vocab USING fts5vocab(fts, 'row');
    """)
    return c


def main(argv=None):
    argv = sys.argv if argv is None else argv
    full, stats = "--full" in argv, "--stats" in argv
    # Several terminals opening at once all trigger a build: whoever loses the lock just exits.
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    lock = open(DB + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if not stats:
            return
    c = connect()
    os.chmod(os.path.dirname(DB), 0o700)
    os.chmod(DB, 0o600)
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    version = c.execute("SELECT value FROM meta WHERE key='policy'").fetchone()
    if version != (POLICY,):
        full = True
    if stats:
        n = c.execute("select count(*) from chunks").fetchone()[0]
        f = c.execute("select count(*) from files").fetchone()[0]
        print(f"files={f} chunks={n} db={os.path.getsize(DB)/1e6:.1f}MB")
        return
    if full:
        # A new generation invalidates every per-session "already injected" state.
        c.execute("INSERT OR REPLACE INTO meta VALUES('generation',?)", (str(uuid.uuid4()),))
        c.executescript("DELETE FROM files; DELETE FROM chunks; DELETE FROM fts;")
    t0, seen, changed, added = time.time(), set(), 0, 0
    for label, pat in SOURCES:
        for path in glob.glob(pat, recursive=True):
            if not safe_path(path) or SKIP_NAME.search(os.path.basename(path)) or not os.path.isfile(path):
                continue
            seen.add(path)
            st = os.stat(path)
            row = c.execute("select mtime,size from files where path=?", (path,)).fetchone()
            if row and abs(row[0] - st.st_mtime) < 1e-6 and row[1] == st.st_size:
                continue
            changed += 1
            ids = [r[0] for r in c.execute("select id from chunks where path=?", (path,))]
            for i in ids:
                c.execute("delete from fts where rowid=?", (i,))
            c.execute("delete from chunks where path=?", (path,))
            for line, role, raw in chunks_of(path, label):
                cur = c.execute("insert into chunks(path,label,line,role,raw) values(?,?,?,?,?)",
                                (path, label, line, role, raw))
                c.execute("insert into fts(rowid,tokens) values(?,?)", (cur.lastrowid, " ".join(seg(raw))))
                added += 1
            c.execute("insert or replace into files values(?,?,?,?)", (path, label, st.st_mtime, st.st_size))
            c.commit()
    # drop files that disappeared
    for (path,) in c.execute("select path from files").fetchall():
        if path not in seen:
            for (i,) in c.execute("select id from chunks where path=?", (path,)).fetchall():
                c.execute("delete from fts where rowid=?", (i,))
            c.execute("delete from chunks where path=?", (path,))
            c.execute("delete from files where path=?", (path,))
    c.execute("INSERT OR REPLACE INTO meta VALUES('policy',?)", (POLICY,))
    c.commit()
    if sys.stdout.isatty() or "--verbose" in argv:
        print(f"changed_files={changed} new_chunks={added} in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
