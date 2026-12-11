"""Shared local-only privacy boundaries for indexing, search and hooks."""
import os
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from .config import CONFIG

HOME = Path.home()
CACHE = CONFIG['cache_dir']
USER_LABEL = CONFIG['user_label']
# Topics that must never be indexed, recalled, listed in the timeline or searched.
# Loaded from config ("private_patterns"); empty by default.
PRIVATE_RE = (re.compile('|'.join('(?:%s)' % p for p in CONFIG['private_patterns']), re.I)
              if CONFIG['private_patterns'] else None)
UUID_RE = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)


def forbidden(value):
    return bool(PRIVATE_RE and PRIVATE_RE.search(str(value)))


def safe_path(path):
    return not forbidden(path) and not forbidden(os.path.realpath(path))


def in_scoped_dir(data):
    """True when the session's cwd or any workspace path sits under a no-inject directory."""
    paths = [data.get('cwd', ''), *(data.get('workspacePaths') or [])]
    roots = [os.path.realpath(r) for r in CONFIG['no_inject_dirs']]
    for value in paths:
        if not isinstance(value, str) or not value:
            continue
        if value.startswith('file://'):
            value = unquote(urlparse(value).path)
        value = os.path.realpath(os.path.expanduser(value))
        for root in roots:
            if value == root or value.startswith(root + os.sep):
                return True
    return False


def disabled(data):
    return (CACHE / 'OFF').exists() or in_scoped_dir(data)


def session_id(data):
    return str(data.get('session_id') or data.get('conversationId') or data.get('thread_id') or '')


def source_session(path):
    """Use the full source UUID in archive headers before considering short filenames."""
    if str(path).endswith('.jsonl'):
        match = UUID_RE.search(str(path))
        if match:
            return match.group().lower()
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            header = handle.read(4096).split('### ' + USER_LABEL)[0]
        match = UUID_RE.search(header)
        if match:
            return match.group().lower()
    except OSError:
        pass
    match = UUID_RE.search(os.path.basename(path))
    return match.group().lower() if match else ''


def same_session(path, sid):
    if not sid:
        return False
    full = source_session(path)
    if full:
        return full == sid.lower()
    # UUIDv7 prefixes are not unique. Unknown-source v7 files cannot
    # safely be attributed to the current session from eight hex digits.
    short = sid[:8].lower()
    if len(sid) > 8 and short.startswith('01'):
        return False
    return bool(re.search(r'(?<![0-9a-f])' + re.escape(short) + r'(?![0-9a-f])', os.path.basename(path).lower()))
