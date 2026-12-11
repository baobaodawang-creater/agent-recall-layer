"""Synthetic fixtures: a small fake archive built from invented Claude Code transcripts.

Everything here is made up: a fictional inventory system called 青鸾仓 ("Qingluan
Depot"), a fictional project codename "Kestrelbay", and filler chatter about code.
No real conversation data is used.
"""
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AGENT_RECALL_CONFIG", os.devnull)  # in-process imports never read a real config

SID = {
    'alpha': 'a1a1a1a1-0000-4000-8000-000000000001',    # Kestrelbay + 青鸾仓 discussion
    'bravo': 'b2b2b2b2-0000-4000-8000-000000000002',    # the only session mentioning Marrowfield
    'charlie': 'c3c3c3c3-0000-4000-8000-000000000003',  # long session -> several volumes
    'delta': 'd4d4d4d4-0000-4000-8000-000000000004',    # Quillmere only inside an excluded range
    'echo': 'e5e5e5e5-0000-4000-8000-000000000005',     # a private-topic turn
}

SUBJECTS = ['这个函数', '那个接口', '测试用例', '日志输出', '配置文件', '部署脚本', '前端页面',
            '数据库迁移', '缓存策略', '错误处理', '单元测试', '命令行参数']
VERBS = ['需要再看一下', '已经改好了', '跑起来有点慢', '可以先放一放', '明天再整理', '我觉得没问题',
         '还要补一个检查', '和文档对不上', '先跑一遍再说', '要拆成两步']
ENGLISH = ['Let me check the logs first.', 'The build passed on the second try.',
           'I will refactor this later.', 'Tests are green now.', 'Can you review the diff?',
           'The retry loop needs a timeout.', 'That flag is read twice.']


def filler(rng):
    return '%s%s，%s%s。' % (rng.choice(SUBJECTS), rng.choice(VERBS), rng.choice(SUBJECTS), rng.choice(VERBS))


def event(kind, text, ts):
    if kind == 'user':
        return {'type': 'user', 'timestamp': ts, 'message': {'role': 'user', 'content': text}}
    return {'type': 'assistant', 'timestamp': ts,
            'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}}


def write_transcript(path, pairs, day='2026-01-05'):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for i, (user, assistant) in enumerate(pairs):
        ts = '%sT12:%02d:%02dZ' % (day, (i // 60) % 60, i % 60)
        lines.append(json.dumps(event('user', user, ts), ensure_ascii=False))
        lines.append(json.dumps(event('assistant', assistant, ts), ensure_ascii=False))
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path


def filler_pairs(rng, n):
    return [(filler(rng), rng.choice(ENGLISH) + ' ' + filler(rng)) for _ in range(n)]


class World:
    def __init__(self, root):
        self.root = root
        self.home = root / 'home'
        self.archive = root / 'archive'
        self.sessions = self.archive / 'sessions'
        self.cache = root / 'cache'
        self.projects = root / 'claude-projects' / '-tmp-demo'
        self.notes = root / 'notes'
        self.clients = root / 'work' / 'clients'
        self.config_path = root / 'config.json'
        for d in (self.home, self.projects, self.notes, self.clients):
            d.mkdir(parents=True, exist_ok=True)
        self.config = {
            'archive_dir': str(self.archive),
            'cache_dir': str(self.cache),
            'claude_projects_dir': str(self.projects.parent),
            'sources': [['archive', str(self.sessions / '*.md')], ['memory', str(self.notes / '*.md')]],
            'private_patterns': [r'project\s*nightjar'],
            'no_inject_dirs': [str(self.clients)],
            'startup_memory': [{'title': 'Notes index', 'path': str(self.notes / 'MEMORY.md'),
                                'hosts': ['codex', 'codex-expanded', 'gemini']}],
            'index_tags': {'inventory': {'keywords': ['青鸾仓', '库存', '盘点'], 'min_hits': 2}},
        }
        self.save_config()

    def save_config(self):
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding='utf-8')

    @property
    def env(self):
        env = dict(os.environ, AGENT_RECALL_CONFIG=str(self.config_path), HOME=str(self.home),
                   TMPDIR=str(self.root))
        src = str(Path(__file__).resolve().parents[1] / 'src')
        env['PYTHONPATH'] = src + os.pathsep + env.get('PYTHONPATH', '')
        return env

    def run(self, module, *args, payload=None, check=True):
        result = subprocess.run([sys.executable, '-m', 'agent_recall.' + module, *args],
                                input=json.dumps(payload, ensure_ascii=False) if payload is not None else '',
                                text=True, capture_output=True, env=self.env, timeout=60)
        if check and result.returncode != 0:
            raise AssertionError('%s failed (%s): %s' % (module, result.returncode, result.stderr))
        return result

    def recall(self, prompt, sid='fresh-session', cwd=None):
        out = self.run('recall_hook', payload={'prompt': prompt, 'session_id': sid,
                                               'cwd': cwd or str(self.home)}).stdout.strip()
        return json.loads(out) if out else {}

    def transcript(self, name):
        return self.projects / (SID[name] + '.jsonl')


def build_corpus(world, filler_turns=220):
    rng = random.Random(7)
    pairs = filler_pairs(rng, filler_turns)
    pairs[10] = ('Kestrelbay 的发布窗口定在周四，先冻结接口。',
                 'Noted: the Kestrelbay release window is Thursday; interfaces freeze first.')
    pairs[40] = ('青鸾仓 的盘点流程要按批次核对库存台账。',
                 '好的，青鸾仓 盘点按批次走，差异超过阈值就报警。')
    pairs[90] = ('Kestrelbay 回滚方案也写一下。', 'Kestrelbay rollback: keep the previous image tagged.')
    pairs[150] = ('青鸾仓 补货阈值改成两周用量。', '已把 青鸾仓 的补货阈值改为两周用量。')
    write_transcript(world.transcript('alpha'), pairs, day='2026-01-05')

    rng = random.Random(8)
    pairs = filler_pairs(rng, filler_turns)
    for i in (5, 50, 100, 160):
        pairs[i] = ('Marrowfield 的数据导入脚本又超时了。', 'Marrowfield import timed out; I will add batching.')
    write_transcript(world.transcript('bravo'), pairs, day='2026-01-06')

    rng = random.Random(9)
    big = [(filler(rng) * 120, rng.choice(ENGLISH) * 40) for _ in range(30)]
    write_transcript(world.transcript('charlie'), big, day='2026-01-07')

    rng = random.Random(10)
    pairs = filler_pairs(rng, filler_turns)
    for i in (180, 190, 200, 210):
        pairs[i] = ('Quillmere 的事以后别再提了。', 'Understood, Quillmere is closed.')
    write_transcript(world.transcript('delta'), pairs, day='2026-01-08')

    rng = random.Random(11)
    pairs = filler_pairs(rng, filler_turns)
    pairs[20] = ('Project Nightjar 的 Hollowcrest 预算先别记。', 'Hollowcrest budget for Project Nightjar: not recorded.')
    pairs[60] = ('Hollowcrest 这个词单独出现也行。', 'Hollowcrest alone is fine.')
    write_transcript(world.transcript('echo'), pairs, day='2026-01-09')

    (world.notes / 'MEMORY.md').write_text(
        '# Notes index\n\n## Active projects\n- [Kestrelbay release](kestrelbay.md) — window Thursday\n'
        '- [青鸾仓 inventory](qingluan.md) — batch counts\n- Project Nightjar budget line\n', encoding='utf-8')
    (world.notes / 'kestrelbay.md').write_text(
        '# Kestrelbay\nFictional project codename used in tests. Kestrelbay ships on Thursdays.\n', encoding='utf-8')
    (world.notes / 'qingluan.md').write_text(
        '# 青鸾仓\n虚构的库存系统：青鸾仓 盘点按批次核对，补货阈值为两周用量。\n', encoding='utf-8')

    for name in SID:
        world.run('capture', str(world.transcript(name)))
    return world


def exclude_from_marker(world, name, marker):
    """Exclude from the first line containing `marker` to the end of that session's first volume."""
    vol = sorted(world.sessions.glob('*_%s.md' % SID[name][:8]))[0]
    lines = vol.read_text(encoding='utf-8').splitlines()
    first = next(i for i, line in enumerate(lines, 1) if marker in line)
    world.config['exclude_ranges'] = [[vol.name, first - 1, None]]  # include the turn header line
    world.save_config()
    return vol.name, first


@pytest.fixture(scope='session')
def world(tmp_path_factory):
    w = World(tmp_path_factory.mktemp('recall-world'))
    build_corpus(w)
    exclude_from_marker(w, 'delta', 'Quillmere')
    w.run('build_index', '--full')
    w.run('refresh_context')
    return w


@pytest.fixture
def small_world(tmp_path):
    w = World(tmp_path)
    rng = random.Random(1)
    write_transcript(w.transcript('alpha'), filler_pairs(rng, 30), day='2026-02-01')
    w.run('capture', str(w.transcript('alpha')))
    return w
