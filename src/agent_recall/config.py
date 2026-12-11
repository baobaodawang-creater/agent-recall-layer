"""Configuration loading.

Everything that used to be a hard-coded path or a private word list lives in one
JSON file. Location: ``$AGENT_RECALL_CONFIG`` if set, otherwise
``~/.config/agent-recall/config.json``. Every key is optional; see
``config.example.json`` in the repository root.
"""
import json
import os
from pathlib import Path


def _expand(value):
    return os.path.expanduser(os.path.expandvars(str(value)))


def config_path():
    return Path(_expand(os.environ.get('AGENT_RECALL_CONFIG', '~/.config/agent-recall/config.json')))


def load():
    path = config_path()
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raw = {}
    return _resolve(raw)


def _resolve(raw):
    cfg = dict(raw)
    archive = Path(_expand(cfg.get('archive_dir', '~/data/agent-archive')))
    cfg['archive_dir'] = archive
    cfg['sessions_dir'] = Path(_expand(cfg.get('sessions_dir', archive / 'sessions')))
    cfg['cache_dir'] = Path(_expand(cfg.get('cache_dir', '~/.cache/agent-recall')))
    cfg['claude_projects_dir'] = Path(_expand(cfg.get('claude_projects_dir', '~/.claude/projects')))
    cfg.setdefault('user_label', 'User')
    cfg.setdefault('assistant_label', 'Claude')
    speakers = cfg.get('speakers') or [cfg['user_label'], cfg['assistant_label'], 'Codex', 'Gemini']
    cfg['speakers'] = list(dict.fromkeys(speakers))
    cfg['sources'] = [(label, _expand(pattern)) for label, pattern in
                      cfg.get('sources') or [('archive', str(cfg['sessions_dir'] / '*.md'))]]
    cfg['exclude_ranges'] = [(name, int(a), None if b is None else int(b))
                             for name, a, b in cfg.get('exclude_ranges') or []]
    cfg['private_patterns'] = list(cfg.get('private_patterns') or [])
    cfg['no_inject_dirs'] = [_expand(p) for p in cfg.get('no_inject_dirs') or []]
    cfg['recall_skip_files'] = set(cfg.get('recall_skip_files') or [])
    cfg['index_tags'] = dict(cfg.get('index_tags') or {})
    cfg['startup_memory'] = [dict(item, path=Path(_expand(item['path'])))
                             for item in cfg.get('startup_memory') or []]
    cfg['compact_priority_sections'] = list(cfg.get('compact_priority_sections') or [])
    cfg['timeline_sources'] = [(agent, Path(_expand(d))) for agent, d in
                               cfg.get('timeline_sources') or [(cfg['assistant_label'], str(cfg['sessions_dir']))]]
    cfg['timeline_raw_sources'] = [(agent, Path(_expand(d)), pattern) for agent, d, pattern in
                                   cfg.get('timeline_raw_sources') or
                                   [(cfg['assistant_label'], str(cfg['claude_projects_dir']), '*.jsonl')]]
    cfg['timeline_exclude'] = list(cfg.get('timeline_exclude') or [])
    cfg['search_groups'] = [(label, [Path(_expand(r)) for r in roots], pattern) for label, roots, pattern in
                            cfg.get('search_groups') or
                            [('archive', [str(archive)], '*.md'),
                             ('claude-raw', [str(cfg['claude_projects_dir'])], '*.jsonl')]]
    cfg['recall'] = dict(cfg.get('recall') or {})
    return cfg


CONFIG = load()
