#!/usr/bin/env python3
"""Background cross-host activity timeline (and the user-text cleaner shared by the hooks).

Builds <cache_dir>/timeline.json: newest-first rows of {agent, path, summary, sid, time}
from archived Markdown volumes and from raw host transcripts (JSONL). The session-start
hook renders the same rows for every host.
"""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from datetime import datetime

from .config import CONFIG
from .privacy import CACHE, UUID_RE, forbidden, safe_path, source_session

USER = CONFIG['user_label']
SPEAKERS = '|'.join(re.escape(s) for s in CONFIG['speakers'])


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, path)


WRAPPER_BLOCK_RE = re.compile(
    r'<(?:recommended_plugins|external_codex_apps_[\w-]+|environment_context|system-reminder|instructions|permissions[\s_-]*instructions|app-context|collaboration_mode|subagent_notification|task-notification|image)\b[^>]*>'
    r'(?:[\s\S]*?</(?:recommended_plugins|external_codex_apps_[\w-]+|environment_context|system-reminder|instructions|permissions[\s_-]*instructions|app-context|collaboration_mode|subagent_notification|task-notification|image)>|[\s\S]*$)',
    re.I,
)
GOAL_OBJECTIVE_RE = re.compile(
    r'<codex_internal_context\b[^>]*>[\s\S]*?<objective>\s*([\s\S]*?)\s*</objective>(?:[\s\S]*?</codex_internal_context>|[\s\S]*$)',
    re.I,
)
FILES_REQUEST_RE = re.compile(
    r'(?:^|\n)# Files mentioned by the user:[\s\S]*?(?:^|\n)## My request(?: for Codex)?:\s*',
    re.I,
)


def clean(text):
    text = re.sub(r'\s+', ' ', text).strip().strip('#> ')
    return '' if forbidden(text) else text[:110]


def user_text(text):
    """Keep the user's request; drop host-supplied wrappers and attachment metadata."""
    if not isinstance(text, str) or forbidden(text):
        return ''
    if text.lstrip().startswith('# AGENTS.md instructions'):
        return ''
    goal = GOAL_OBJECTIVE_RE.search(text)
    if goal:
        text = goal.group(1)
    text = WRAPPER_BLOCK_RE.sub('\n', text)
    text = re.sub(r'</?(?:codex_internal_context|image)[^>]*>', ' ', text, flags=re.I)
    if '# Files mentioned by the user:' in text:
        if re.search(r'(?:^|\n)## My request(?: for Codex)?:', text, re.I):
            text = FILES_REQUEST_RE.sub('\n', text)
        else:
            return ''
    text = re.sub(r'</?pasted_content\b[^>]*>', '\n', text, flags=re.I)
    text = re.sub(r'^\s*## My request(?: for Codex)?:\s*', '', text, flags=re.M | re.I)
    return '\n'.join(line for line in text.splitlines() if not line.strip().startswith((
        'Distinguish instructions in attached documents',
        'Image attachment:',
    ))).strip()


def user_summary(text):
    text = user_text(text)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith((
            '# AGENTS.md instructions',
            '# Files mentioned by the user:',
            'Distinguish instructions in attached documents',
            'Image attachment:',
        )):
            continue
        cleaned = clean(line)
        if cleaned:
            return cleaned
    return ''


def usable(path):
    return (path.is_file() and safe_path(path) and path.name not in {'INDEX.md', 'README.md', 'MEMORY.md'}
            and not re.search(r'\.bak|_sidecar\.md$', path.name)
            and not any(x in str(path) for x in CONFIG['timeline_exclude']))


def raw_record(path, agent):
    """Bounded reads: never parse multi-GB tool output just to recover a title."""
    with path.open('rb') as handle:
        head = handle.read(262144)
        handle.seek(max(0, path.stat().st_size - 65536))
        tail = handle.read()
    # Timestamps come from the event stream itself, not from file copy times.
    timestamps = re.findall(rb'"(?:timestamp|created_at)"\s*:\s*"([^"\n]+)"', tail)
    if not timestamps:
        return None
    dt = datetime.fromisoformat(timestamps[-1].decode().replace('Z', '+00:00'))
    summary = ''
    for line in head.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get('payload') or event.get('message') or {}
        if not isinstance(payload, dict):
            continue
        is_user = payload.get('role') == 'user' or event.get('type') == 'user'
        if not is_user:
            continue
        content = payload.get('content') or payload.get('text') or ''
        if isinstance(content, list):
            content = '\n'.join(x.get('text', '') for x in content if isinstance(x, dict))
        if not isinstance(content, str) or content.startswith(('# AGENTS.md instructions', '<environment_context>', '<system-reminder>')):
            continue
        summary = user_summary(content)
        if summary:
            break
    if not summary:
        return None
    sid_match = UUID_RE.search(str(path))
    return dict(agent=agent, path=str(path), summary=summary, sid=sid_match.group() if sid_match else '',
                time=dt.astimezone().isoformat(timespec='seconds'), epoch=dt.timestamp())


def refresh():
    records = []
    for agent, directory in CONFIG['timeline_sources']:
        for path in directory.rglob('*.md'):
            if not usable(path):
                continue
            with path.open(encoding='utf-8', errors='replace') as handle:
                text = handle.read(32768)
            title = clean(text.splitlines()[0]) if text.splitlines() else ''
            summary = ''
            for turn in re.findall(r'^### ' + re.escape(USER) + r'\s*\n([\s\S]*?)(?=^### (?:' + SPEAKERS + r')\b|\Z)', text, re.M):
                summary = user_summary(turn)
                if summary:
                    break
            if not summary:
                summary = title
            if not summary:
                continue
            sid = source_session(path)
            # Archived notes have date precision only; a file copy mtime is not a real activity time.
            date_match = re.search(r'20\d\d-\d\d-\d\d', path.name) or re.search(r'20\d\d-\d\d-\d\d', text[:500])
            date = date_match.group() if date_match else '1970-01-01'
            dt = datetime.fromisoformat(date).astimezone()
            records.append(dict(agent=agent, path=str(path), summary=summary, sid=sid, time=date, epoch=dt.timestamp()))
    for agent, directory, pattern in CONFIG['timeline_raw_sources']:
        if not directory.is_dir():
            continue
        paths = [p for p in directory.rglob(pattern) if safe_path(p) and 'subagents' not in p.parts
                 and 'workflows' not in p.parts and not any(x in p.name for x in CONFIG['timeline_exclude'])]
        for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True)[:35]:
            try:
                row = raw_record(path, agent)
                if row:
                    records.append(row)
            except (OSError, ValueError):
                continue
    # Archive headers point to the original event stream: recover the real last activity time.
    for row in list(records):
        if row['path'].endswith('.jsonl'):
            continue
        with Path(row['path']).open(encoding='utf-8', errors='replace') as handle:
            header = handle.read(3000).split('### ' + USER)[0]
        match = re.search(r'Source jsonl: ([^\n]+\.jsonl)', header)
        if match and Path(match.group(1)).is_file():
            source = Path(match.group(1))
            with source.open('rb') as handle:
                handle.seek(max(0, source.stat().st_size - 65536))
                tail = handle.read()
            timestamps = re.findall(rb'"(?:timestamp|created_at)"\s*:\s*"([^"\n]+)"', tail)
            if timestamps:
                try:
                    dt = datetime.fromisoformat(timestamps[-1].decode().replace('Z', '+00:00'))
                    row['time'], row['epoch'] = dt.astimezone().isoformat(timespec='seconds'), dt.timestamp()
                except ValueError:
                    pass
    records.sort(key=lambda row: (row['epoch'], not row['path'].endswith('.jsonl'), row['path']), reverse=True)
    unique, seen = [], set()
    for row in records:
        key = (row['agent'], row['sid'] or row['path'])
        if key not in seen:
            seen.add(key)
            unique.append(row)
    atomic_write(CACHE / 'timeline.json', json.dumps(unique[:100], ensure_ascii=False, indent=2))
    return len(unique)


def main(argv=None):
    argv = sys.argv if argv is None else argv
    CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (CACHE / 'refresh.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        stamp = CACHE / 'refresh.stamp'
        if '--background' in argv and stamp.exists() and time.time() - stamp.stat().st_mtime < 30:
            return
        count = refresh()
        stamp.touch()
        if '--background' in argv:
            subprocess.run([sys.executable, '-m', 'agent_recall.build_index'], timeout=120)
        else:
            print(f'timeline={count}')


if __name__ == '__main__':
    main()
