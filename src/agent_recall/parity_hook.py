#!/usr/bin/env python3
"""Session-start context and per-prompt recall adapter shared by several agent hosts.

    python -m agent_recall.parity_hook <format> <event> [--full-index] [--no-background]

format: claude | codex | gemini | gemini-cli
event:  SessionStart  -> memory navigation + recent cross-host timeline
        Refresh       -> schedule a background timeline / index refresh, inject nothing
        BeforeAgent   -> (gemini-cli) per-prompt recall from the "prompt" field
        anything else -> (gemini) per-prompt recall from the "lastUserInput" field

Every host gets the same navigation sources and the same timeline rows; only the
output envelope and the size budget differ. A scoped-out working directory or the
OFF switch file produces an empty result for every host.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

from .config import CONFIG
from .privacy import CACHE, disabled, forbidden, same_session, session_id

MAX_MEMORY_CHARS = 32000
_LINK_TITLE_RE = re.compile(r'\[([^\]]+)\]\([^)]+\)')
CODEX_MAX_MEMORY_BYTES = 2100
CODEX_STARTUP_BYTES = 7600
# Expanded desktop startup (--full-index) budget before falling back to the compact form.
DESKTOP_STARTUP_BYTES = 60000
TIMELINE_ROWS = 15


def byte_clip(text, limit):
    return text.encode('utf-8')[:max(0, limit)].decode('utf-8', errors='ignore')


def compact_memory(text, max_bytes=CODEX_MAX_MEMORY_BYTES):
    """Bounded navigation, not a lossless copy. Every omission routes back to source line numbers."""
    sections = []
    for number, raw in enumerate(text.splitlines(), 1):
        if forbidden(raw) or not raw.strip():
            continue
        if raw.startswith('#') or not sections:
            sections.append([number, raw.strip() if raw.startswith('#') else '# (body)', []])
        if not raw.startswith('#'):
            sections[-1][2].extend(_LINK_TITLE_RE.findall(raw) or [raw.strip().lstrip('- ')])
    if not sections:
        return ''
    route = 'Omitted items / full titles: see the source file at the listed line numbers. Navigation only.'
    if max_bytes < len(route.encode()):
        return byte_clip('see source file', max_bytes)
    priority = CONFIG['compact_priority_sections']

    def rank(heading):
        for i, name in enumerate(priority):
            if name in heading:
                return i
        return len(priority)
    # Priority sections first; unknown / new sections still get a line-number route.
    sections.sort(key=lambda x: (rank(x[1]), x[0]))
    out = [route]
    budget = max_bytes - len(route.encode()) - 1
    for i, (line, heading, items) in enumerate(sections):
        remaining = len(sections) - i
        cap = min(500, budget // min(remaining, 10))
        prefix = f'L{line} ' + byte_clip(heading, 72)
        if cap < len(prefix.encode()) + 12:
            tail = f'{remaining} more sections from L{line} in the source file.'
            if len(tail.encode()) + 1 <= budget:
                out.append(tail)
            break
        body = ' · '.join(byte_clip(x, 54) for x in items)
        candidate = prefix + (': ' + body if body else '')
        rendered = byte_clip(candidate, cap - 4) + ('…' if len(candidate.encode()) > cap - 4 else '')
        out.append(rendered)
        budget -= len(rendered.encode()) + 1
    result = '\n'.join(out)
    assert len(result.encode()) <= max_bytes
    return result


def memory_sources(fmt):
    """Configured navigation files for this host format. "hosts" lists the formats that
    should receive a file (e.g. leave "claude" out for a file Claude Code already loads natively)."""
    return [item for item in CONFIG['startup_memory']
            if fmt in item.get('hosts', ['claude', 'codex', 'codex-expanded', 'gemini'])]


def timeline_rows(data):
    timeline = CACHE / 'timeline.json'
    rows = json.loads(timeline.read_text()) if timeline.is_file() else []
    sid = session_id(data)
    return [(i, row) for i, row in enumerate(rows, 1)
            if not (sid and row.get('sid') == sid)
            and not same_session(row.get('path', ''), sid)
            and not forbidden(json.dumps(row, ensure_ascii=False))][:TIMELINE_ROWS]


def envelope_size(text):
    return len(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': text}},
                          ensure_ascii=False).encode())


def codex_startup(data):
    """Compact form for hosts with a small startup budget (~2500 tokens).
    UTF-8 bytes are a conservative transport bound, not a tokenizer count.
    Long timeline paths are routed by row number into a content-addressed JSON file."""
    parts = []
    for item in memory_sources('codex'):
        source = item['path']
        parts.append(f"[{item.get('title', 'Navigation')} · compact · source {source}]")
        parts.append(compact_memory(source.read_text(), CODEX_MAX_MEMORY_BYTES) if source.is_file()
                     else f'{source} does not exist.')
    selected = timeline_rows(data)
    route_rows = {str(i): row for i, row in selected}
    route_data = json.dumps(route_rows, ensure_ascii=False, sort_keys=True)
    route_key = hashlib.sha256(route_data.encode()).hexdigest()
    route_dir = CACHE / 'startup-routes'
    route_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    route = route_dir / (route_key + '.json')
    if not route.exists():
        temp = route.with_suffix(f'.{os.getpid()}.tmp')
        temp.write_text(route_data)
        temp.chmod(0o600)
        os.replace(temp, route)
    header_at = len(parts)
    parts.append(f'[Recent cross-host timeline] newest first; full summary / path under the row key in {route}.')
    row_cap = max(100, (CODEX_STARTUP_BYTES - len('\n'.join(parts).encode()) - 360) // max(1, len(selected)))
    for i, row in selected:
        head = f"[{byte_clip(str(row.get('agent', '?')), 24)}] {byte_clip(str(row.get('time', '')), 32)} row={i} "
        summary = byte_clip(str(row.get('summary', '')), 66)
        path = str(row.get('path', ''))
        suffix = (' · ' + path if len(path.encode()) <= 130 and len((head + summary + ' · ' + path).encode()) <= row_cap
                  else ' · path: see row')
        parts.append(head + summary + suffix)
    result = '\n'.join(parts)
    # JSON escaping counts too. Drop only the optional navigation preview (keep its source
    # route and every timeline row) when escaping eats the reserve.
    if envelope_size(result) > 8000:
        parts = [p for p in parts[:header_at] if p.startswith('[')] + parts[header_at:]
        result = '\n'.join(parts)
    # Explicit hard validation; never silently chop the final timeline rows.
    if envelope_size(result) > 8000 or len(result.encode()) > CODEX_STARTUP_BYTES:
        raise ValueError('compact startup exceeds the transport budget')
    return result


def parse_json_stream(text):
    """Some hosts send several JSON objects back to back; merge them, keeping every workspace path."""
    merged, found = {}, False
    workspace_paths = []
    dec = json.JSONDecoder()
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in ' \r\n\t':
            i += 1
        if i >= n:
            break
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            return None, False
        i = end
        if isinstance(obj, dict):
            found = True
            paths = obj.get('workspacePaths') or []
            if not isinstance(paths, list):
                return None, False
            for path in [obj.get('cwd'), *paths]:
                if path and path not in workspace_paths:
                    workspace_paths.append(path)
            for k, v in obj.items():
                merged.setdefault(k, v)
        else:
            return None, True
    if workspace_paths:
        merged['workspacePaths'] = workspace_paths
    return (merged if found else None), found


def read_payload():
    """Read stdin for at most 200 ms; some hosts keep stdin open after writing the payload."""
    raw = b''
    deadline = time.monotonic() + .2
    fd = sys.stdin.fileno()
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        parsed, complete = parse_json_stream(raw.decode('utf-8', errors='replace')) if raw else (None, False)
        wait = min(.005, rem) if complete else rem
        if not select.select([fd], [], [], wait)[0]:
            return parsed
        chunk = os.read(fd, 65536)
        if not chunk:
            parsed, _ = parse_json_stream(raw.decode('utf-8', errors='replace')) if raw else (None, False)
            return parsed
        raw += chunk
    parsed, _ = parse_json_stream(raw.decode('utf-8', errors='replace')) if raw else (None, False)
    return parsed


def output(fmt, event, context):
    if not context:
        return {}
    if fmt == 'gemini':
        return {'injectSteps': [{'systemMessage': {'systemMessage': context}}]}
    result = {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': context}}
    if fmt == 'codex' and event == 'SessionStart':
        if len(json.dumps(result, ensure_ascii=False).encode()) > 8000:
            raise ValueError('complete JSON envelope exceeds 8000 bytes')
    return result


def startup(data, fmt='gemini'):
    if disabled(data):
        return ''
    if fmt == 'codex':
        return codex_startup(data)
    lines = []
    for item in memory_sources(fmt):
        source = item['path']
        if not source.is_file():
            continue
        kept, used = [], 0
        limit = int(item.get('max_chars', MAX_MEMORY_CHARS))
        for line in source.read_text().splitlines():
            if forbidden(line):
                continue
            if used + len(line) + 1 > limit:
                break
            kept.append(line)
            used += len(line) + 1
        if kept:
            lines += [f"[{item.get('title', 'Navigation')} · source {source}]", '\n'.join(kept)]
    selected = timeline_rows(data)
    if selected or (CACHE / 'timeline.json').is_file():
        lines.append('[Recent cross-host timeline] newest first. Match by topic; do not blindly resume the latest row.')
        for _, row in selected:
            lines.append(f"[{row['agent']}] {row['time']} {row['summary']} · {row['path']}")
    result = '\n'.join(lines)
    if fmt == 'codex-expanded' and len(result.encode()) > DESKTOP_STARTUP_BYTES:
        return codex_startup(data)
    return result


def schedule_refresh():
    subprocess.Popen([sys.executable, '-m', 'agent_recall.refresh_context', '--background'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def gemini_recall(data):
    """Run the shared recall hook for hosts that fire on every invocation, de-duplicated
    per conversation by a hash of the latest prompt."""
    if disabled(data):
        return ''
    sid = session_id(data)
    prompt = data.get('lastUserInput') or ''
    if not sid or not isinstance(prompt, str) or not prompt.strip() or forbidden(prompt):
        return ''
    CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(sid.encode()).hexdigest()
    state_path = CACHE / ('agy-' + key + '.json')
    # The file lock also covers concurrent identical invocations: losers return immediately.
    # Only the latest prompt is kept, so A -> B -> A is recalled again.
    with open(CACHE / ('agy-' + key + '.lock'), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return ''
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        try:
            if json.loads(state_path.read_text()).get('prompt') == digest:
                return ''
        except (OSError, ValueError):
            pass
        request = dict(data, session_id=sid, prompt=prompt)
        result = subprocess.run([sys.executable, '-m', 'agent_recall.recall_hook'],
                                input=json.dumps(request), text=True, capture_output=True, timeout=2.8)
        if result.returncode:
            return ''
        obj = json.loads(result.stdout or '{}')
        context = obj.get('hookSpecificOutput', {}).get('additionalContext', '')
        temp = state_path.with_suffix('.tmp')
        temp.write_text(json.dumps({'prompt': digest}))
        os.replace(temp, state_path)
        return context


def main(argv=None):
    argv = sys.argv if argv is None else argv
    fmt, event = argv[1:3]
    if fmt == 'codex' and event == 'SessionStart' and '--full-index' in argv[3:]:
        fmt = 'codex-expanded'
    data = read_payload()
    if data is None:
        print('{}')
        return
    if event == 'Refresh':
        schedule_refresh()
        context = ''
    elif event == 'SessionStart':
        context = startup(data, 'gemini' if fmt == 'gemini-cli' else fmt)
        if '--no-background' not in argv:
            schedule_refresh()
    elif fmt == 'gemini-cli' and event == 'BeforeAgent':
        context = gemini_recall(dict(data, lastUserInput=data.get('prompt', '')))
    else:
        context = gemini_recall(data)
    print(json.dumps(output(fmt, event, context), ensure_ascii=False))


def run():
    try:
        main()
    except Exception:
        print('{}')


if __name__ == '__main__':
    run()
