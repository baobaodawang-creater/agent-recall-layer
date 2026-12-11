import os
import random
import sqlite3
import time

from conftest import SID, filler_pairs, write_transcript


def test_volumes_and_total_index(world):
    long_vols = sorted(world.sessions.glob('*_%s*.md' % SID['charlie'][:8]))
    assert len(long_vols) >= 2, long_vols
    assert long_vols[0].name.endswith('_c3c3c3c3.md') and long_vols[1].name.endswith('_c3c3c3c3_p02.md')
    for vol in long_vols:
        assert len(vol.read_bytes()) < 130_000
        assert SID['charlie'] in vol.read_text(encoding='utf-8').splitlines()[1]  # source uuid in header
    index = (world.archive / 'INDEX.md').read_text(encoding='utf-8').splitlines()
    rows = [line for line in index if line.startswith('- ')]
    assert len(rows) == len(SID)
    assert rows[0].startswith('- 2026-01-09')  # newest first
    alpha = next(r for r in rows if SID['alpha'][:8] in r)
    assert '220 user turns' in alpha and '[inventory]' in alpha


def test_shorter_source_never_shrinks_archive(small_world):
    w = small_world
    vol = next(w.sessions.glob('*_a1a1a1a1.md'))
    before = vol.read_text(encoding='utf-8')
    # simulate a compacted transcript: fewer user turns, newer mtime, older than the live window
    write_transcript(w.transcript('alpha'), filler_pairs(random.Random(2), 5), day='2026-02-01')
    old = time.time() - 3600
    os.utime(w.transcript('alpha'), (old + 60, old + 60))
    os.utime(vol, (old, old))
    out = w.run('capture', '--scan-backfill', '--dry').stdout
    assert 'skip-archive-fuller=1' in out
    w.run('capture', '--scan-backfill')
    assert vol.read_text(encoding='utf-8') == before


def test_backfill_archives_missing_session(small_world):
    w = small_world
    path = write_transcript(w.transcript('bravo'), filler_pairs(random.Random(3), 4), day='2026-02-02')
    old = time.time() - 3600
    os.utime(path, (old, old))
    w.run('capture', '--scan-backfill')
    assert list(w.sessions.glob('*_b2b2b2b2.md'))


def test_sid8_collision_keeps_foreign_volume(small_world):
    w = small_world
    other = 'a1a1a1a1-9999-4999-8999-999999999999'  # same 8-hex prefix as alpha
    path = write_transcript(w.projects / (other + '.jsonl'), filler_pairs(random.Random(4), 3), day='2026-02-01')
    w.run('capture', str(path))
    names = sorted(p.name for p in w.sessions.glob('2026-02-01_a1a1a1a1*.md'))
    assert '2026-02-01_a1a1a1a1.md' in names and len(names) == 2, names
    assert other in (w.sessions / [n for n in names if n != '2026-02-01_a1a1a1a1.md'][0]).read_text()


def test_hook_mode_reads_transcript_path(small_world):
    w = small_world
    path = write_transcript(w.transcript('delta'), [('第一句', '第一句的回答')], day='2026-02-03')
    w.run('capture', '--hook', payload={'transcript_path': str(path)})
    assert list(w.sessions.glob('2026-02-03_d4d4d4d4.md'))
    w.run('capture', '--hook', payload={'transcript_path': str(w.root / 'subagents' / 'x.jsonl')})


def test_incremental_index(small_world):
    w = small_world
    first = w.run('build_index', '--verbose').stdout
    assert 'changed_files=1' in first, first
    assert 'changed_files=0' in w.run('build_index', '--verbose').stdout
    path = write_transcript(w.transcript('bravo'), [('Saltmarsh 的迁移脚本写好了。', 'Saltmarsh migration is ready.')],
                            day='2026-02-04')
    w.run('capture', str(path))
    out = w.run('build_index', '--verbose').stdout
    assert 'changed_files=1' in out, out
    db = sqlite3.connect(w.cache / 'index.sqlite')
    assert db.execute("select count(*) from chunks where raw like '%Saltmarsh%'").fetchone()[0] == 2
    for vol in w.sessions.glob('*_b2b2b2b2.md'):
        vol.unlink()
    w.run('build_index')
    assert db.execute("select count(*) from chunks where raw like '%Saltmarsh%'").fetchone()[0] == 0
    assert oct((w.cache / 'index.sqlite').stat().st_mode)[-3:] == '600'


def test_index_lock_lets_second_builder_exit(small_world):
    import fcntl
    w = small_world
    w.cache.mkdir(parents=True, exist_ok=True)
    with open(w.cache / 'index.sqlite.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = w.run('build_index', '--verbose')
        assert out.returncode == 0 and out.stdout == ''
    assert not (w.cache / 'index.sqlite').exists()


def test_excluded_range_and_private_turns_not_indexed(world):
    db = sqlite3.connect(world.cache / 'index.sqlite')
    assert db.execute("select count(*) from chunks where raw like '%Quillmere%'").fetchone()[0] == 0
    assert db.execute("select count(*) from chunks where raw like '%Nightjar%'").fetchone()[0] == 0
    assert db.execute("select count(*) from chunks where raw like '%Hollowcrest alone%'").fetchone()[0] == 1
    labels = dict(db.execute('select label, count(*) from chunks group by label').fetchall())
    assert labels['memory'] == 2 and labels['archive'] > 1500
    roles = {r for (r,) in db.execute('select distinct role from chunks')}
    assert roles == {'User', 'Claude', 'memory', 'note'}  # 'note' = volume header lines before the first turn


def test_search_cli(world):
    out = world.run('search', 'Marrowfield', '超时').stdout
    assert SID['bravo'][:8] in out and SID['alpha'][:8] not in out
    assert 'no file contains' in world.run('search', 'Marrowfield', 'Kestrelbay').stdout
    assert 'excluded' in world.run('search', 'project nightjar').stdout
    only = world.run('search', '--only', 'archive', 'Kestrelbay').stdout
    assert '== archive' in only and 'claude-raw' not in only
