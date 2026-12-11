import json

from conftest import SID


def ctx(result):
    return result.get('hookSpecificOutput', {}).get('additionalContext', '')


def test_strong_latin_name_is_injected(world):
    text = ctx(world.recall('Kestrelbay 那边的发布窗口是哪天来着？', sid='s-latin'))
    assert text.startswith('[Archive recall · unverified]')
    assert 'kestrelbay' in text.splitlines()[0]
    body = text.splitlines()[1:]
    assert 1 <= len(body) <= 3
    assert body[0].endswith('Kestrelbay ships on Thursdays.') or 'notes' in body[0]  # curated notes first
    assert any(SID['alpha'][:8] in line for line in body)


def test_out_of_dictionary_chinese_name_is_joined_and_injected(world):
    text = ctx(world.recall('青鸾仓 的补货规则再说一遍', sid='s-cjk'))
    assert '青鸾仓' in text.splitlines()[0]
    assert '两周用量' in text


def test_small_talk_injects_nothing(world):
    for prompt in ('今天天气不错，随便聊聊吧', 'thanks, that looks fine to me',
                   '这个函数需要再看一下，测试用例已经改好了', 'opus5 和 gpt5 哪个快一点'):
        assert world.recall(prompt, sid='s-chat') == {}, prompt


def test_same_session_injects_a_term_once(world):
    assert ctx(world.recall('Marrowfield 导入怎么处理的？', sid='s-dedup'))
    assert world.recall('Marrowfield 导入还有别的坑吗？', sid='s-dedup') == {}
    assert ctx(world.recall('Marrowfield 导入还有别的坑吗？', sid='s-dedup-other'))


def test_current_session_is_never_recalled(world):
    # Marrowfield appears only in session bravo, so asking from inside bravo yields nothing.
    assert world.recall('Marrowfield 导入怎么处理的？', sid=SID['bravo']) == {}


def test_dialogue_only_name_capped_and_private_turn_skipped(world):
    text = ctx(world.recall('Hollowcrest 是什么来着', sid='s-l2'))
    lines = text.splitlines()[1:]
    assert 1 <= len(lines) <= 2
    assert 'Nightjar' not in text and '预算' not in text


def test_excluded_range_is_not_recalled(world):
    assert world.recall('Quillmere 后来怎么样了', sid='s-excl') == {}


def test_private_topic_prompt_is_ignored(world):
    assert world.recall('Project Nightjar 和 Kestrelbay 有关系吗', sid='s-priv') == {}


def test_scoped_out_directory_injects_nothing(world):
    cwd = str(world.clients / 'some-client')
    assert world.recall('Kestrelbay 的发布窗口？', sid='s-scope', cwd=cwd) == {}
    payload = {'cwd': cwd, 'session_id': 'x'}
    for fmt in ('claude', 'codex', 'gemini'):
        out = world.run('parity_hook', fmt, 'SessionStart', '--no-background', payload=payload).stdout
        assert json.loads(out) == {}
    # a workspace path (as a file:// URI) inside the scoped directory is enough
    payload = {'cwd': str(world.home), 'workspacePaths': ['file://' + cwd], 'session_id': 'x'}
    out = world.run('parity_hook', 'gemini', 'SessionStart', '--no-background', payload=payload).stdout
    assert json.loads(out) == {}


def test_off_switch(world):
    flag = world.cache / 'OFF'
    flag.touch()
    try:
        assert world.recall('Kestrelbay 的发布窗口？', sid='s-off') == {}
        out = world.run('parity_hook', 'claude', 'SessionStart', '--no-background',
                        payload={'cwd': str(world.home), 'session_id': 'x'}).stdout
        assert json.loads(out) == {}
    finally:
        flag.unlink()


def startup(world, fmt, sid='host-check', extra=()):
    out = world.run('parity_hook', fmt, 'SessionStart', '--no-background', *extra,
                    payload={'cwd': str(world.home), 'session_id': sid}).stdout
    return json.loads(out)


def test_hosts_get_the_same_timeline(world):
    timeline = json.loads((world.cache / 'timeline.json').read_text())
    assert {row['sid'] for row in timeline} >= {SID['alpha'], SID['bravo']}
    claude = startup(world, 'claude')['hookSpecificOutput']['additionalContext']
    expanded = startup(world, 'codex', extra=('--full-index',))['hookSpecificOutput']['additionalContext']
    compact = startup(world, 'codex')['hookSpecificOutput']['additionalContext']
    gemini = startup(world, 'gemini')['injectSteps'][0]['systemMessage']['systemMessage']
    summaries = {row['summary'] for row in timeline[:15]}
    for text in (claude, expanded, gemini):
        rows = [line for line in text.splitlines() if line.startswith('[Claude]')]
        assert {s for s in summaries if any(s in r for r in rows)} == summaries
    compact_rows = [line for line in compact.splitlines() if line.startswith('[Claude]')]
    assert len(compact_rows) == len(summaries)
    assert len(json.dumps(startup(world, 'codex'), ensure_ascii=False).encode()) <= 8000
    # navigation file: configured for codex/gemini, not for claude (which loads its own)
    assert 'Kestrelbay release' in expanded and 'Kestrelbay release' in gemini
    assert 'Kestrelbay release' not in claude
    for text in (claude, expanded, compact, gemini):
        assert 'Nightjar' not in text
    # the current session is left out of its own timeline
    own = startup(world, 'claude', sid=SID['alpha'])['hookSpecificOutput']['additionalContext']
    assert SID['alpha'][:8] not in own and SID['bravo'][:8] in own


def test_gemini_adapter_returns_the_same_recall(world):
    prompt = '青鸾仓 盘点差异怎么报警'
    direct = ctx(world.recall(prompt, sid='host-a'))
    out = world.run('parity_hook', 'gemini', 'PreInvocation',
                    payload={'cwd': str(world.home), 'conversationId': 'host-b', 'lastUserInput': prompt}).stdout
    via_gemini = json.loads(out)['injectSteps'][0]['systemMessage']['systemMessage']
    assert via_gemini == direct
    # the same prompt fired twice in one conversation (hosts may re-invoke) is injected once
    again = world.run('parity_hook', 'gemini', 'PreInvocation',
                      payload={'cwd': str(world.home), 'conversationId': 'host-b', 'lastUserInput': prompt}).stdout
    assert json.loads(again) == {}
    cli = world.run('parity_hook', 'gemini-cli', 'BeforeAgent',
                    payload={'cwd': str(world.home), 'session_id': 'host-c', 'prompt': prompt}).stdout
    assert json.loads(cli)['hookSpecificOutput']['additionalContext'] == direct


def test_concatenated_payloads_are_merged():
    from agent_recall.parity_hook import parse_json_stream
    merged, ok = parse_json_stream('{"cwd": "/a", "session_id": "s"} {"workspacePaths": ["/b"]}')
    assert ok and merged['session_id'] == 's' and merged['workspacePaths'] == ['/a', '/b']
