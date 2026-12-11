# agent-recall-layer

A local, verbatim archive of AI coding-agent sessions, plus a hook that quietly reminds the agent of old conversations when you mention something rare that it has seen before.

This is extracted from a private working setup that ran across Claude Code, Codex and Gemini hosts. The real archive, the index, personal configuration (word lists, excluded ranges, private-topic rules, directory names) and a few host-specific modules are not included. Built with AI coding agents in the loop; design, review and acceptance by the author.

## What it does

1. **Archive** (`agent_recall.capture`). A Claude Code `Stop` hook reads the session transcript (JSONL) and writes the plain user/assistant dialogue to Markdown volumes (`<date>_<sid8>.md`, `_p02`, ... split at about 120 KB on turn boundaries), then rebuilds `INDEX.md`. Tool calls, thinking blocks and system notices are dropped. A `SessionStart` backfill picks up sessions that crashed before a clean `Stop`, and never replaces an archive with a shorter (compacted) transcript.
2. **Index** (`agent_recall.build_index`). Splits volumes and optional curated notes into turn-sized chunks, normalises Traditional to Simplified Chinese (OpenCC), segments with jieba, and stores everything in SQLite FTS5. Incremental by mtime and size, with a file lock so several terminals starting at once do not fight. Configured line ranges and private-topic turns never enter the index.
3. **Recall hook** (`agent_recall.recall_hook`). On every user message it looks for terms that are rare in the archive but present in it (usually proper names: project codenames, systems, people), queries the index, and injects at most three short snippets labelled as unverified leads. If nothing is confident, it injects nothing.
4. **Multi-host startup** (`agent_recall.parity_hook`, `agent_recall.refresh_context`). At session start every host gets the same navigation notes and the same "recent activity across hosts" timeline. Only the output envelope and size budget differ per host. Configured directories (for example client work) and a global OFF file produce zero injection everywhere.
5. **Search CLI** (`agent-recall-search`). Literal AND search over the archive and raw transcripts with ripgrep. It prints file paths only, never content.

Everything runs locally. There are no network calls and no LLM calls anywhere in the package.

## Design choices

**Rare names instead of semantic similarity.** The failure this solves is "the agent has no idea what *Kestrelbay* is, although we discussed it for two hours last month." Proper names are exactly what embeddings blur and what keyword search nails. A rare token that appears in the archive is a strong signal that the user is referring back to something specific; a semantically similar paragraph about "deployment" usually is not. So the hook scores candidates by document frequency in the archive (Latin words, out-of-dictionary Chinese names re-joined from single characters, rare dictionary names), checks how concentrated they are in curated notes, and only then searches.

**Better nothing than padding.** Injected context costs attention and can mislead. The hook has a stop list for colloquial and function words and AI model names, rejects id-like tokens, separates strong from weak candidates and queries only the strong ones, applies a bm25 floor, caps at three snippets (two when the only trigger is a name never promoted into notes), takes one snippet per source session, injects each term once per session, and never recalls the current session. Most messages inject nothing.

**Leads, not evidence.** Every injection starts with `[Archive recall · unverified]` and points to `file:line`. The intended behaviour is that the agent re-opens the source before quoting or claiming "you said X". Snippets are 220 characters and can be cut mid-thought.

**Fail open, stay fast.** Any exception exits silently with no output, and a 3-second alarm kills the hook, so a broken index never blocks a message.

## Install

Requires Python 3.10+ and, for the search CLI, [ripgrep](https://github.com/BurntSushi/ripgrep) on `PATH`.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
mkdir -p ~/.config/agent-recall
cp config.example.json ~/.config/agent-recall/config.json   # then edit paths
```

All settings live in one JSON file: `$AGENT_RECALL_CONFIG`, or `~/.config/agent-recall/config.json`. Every key is optional. Defaults: archive in `~/data/agent-archive`, cache and index in `~/.cache/agent-recall`, Claude Code transcripts read from `~/.claude/projects`. See `config.example.json` for exclusion ranges, private-topic patterns, no-inject directories, startup navigation files, timeline sources and threshold overrides.

Manual use:

```bash
.venv/bin/python -m agent_recall.capture /path/to/session.jsonl   # archive one transcript
.venv/bin/python -m agent_recall.build_index --verbose             # incremental index
.venv/bin/python -m agent_recall.refresh_context                   # rebuild the timeline
echo '{"prompt":"what did we decide for Kestrelbay","session_id":"x","cwd":"/tmp"}' \
  | .venv/bin/python -m agent_recall.recall_hook --debug
.venv/bin/agent-recall-search Kestrelbay rollback
```

## Hooking it into Claude Code

`examples/claude-code-settings.json` shows the three hooks for `settings.json` (replace `/path/to/venv`):

- `SessionStart`: `python -m agent_recall.parity_hook claude SessionStart` (navigation + timeline, and schedules a background timeline/index refresh) and `python -m agent_recall.capture --scan-backfill` (async).
- `UserPromptSubmit`: `python -m agent_recall.recall_hook`.
- `Stop`: `python -m agent_recall.capture --hook`.

## Other hosts

What the code supports, as verified by the tests (`tests/test_recall_and_hosts.py`). The exact hook configuration syntax of each host is not covered here.

| invocation | reads from stdin | prints |
|---|---|---|
| `parity_hook claude SessionStart` | `cwd`, `session_id` | `{"hookSpecificOutput": {"hookEventName": ..., "additionalContext": ...}}` |
| `parity_hook codex SessionStart [--full-index]` | `cwd`, `session_id` | same envelope; compact form kept under 8000 bytes, `--full-index` for the expanded form |
| `parity_hook gemini SessionStart` | `cwd`, `workspacePaths` | `{"injectSteps": [{"systemMessage": {"systemMessage": ...}}]}` |
| `parity_hook gemini PreInvocation` | `conversationId`, `lastUserInput` | per-prompt recall in the `injectSteps` envelope; the same prompt in the same conversation is injected once |
| `parity_hook gemini-cli BeforeAgent` | `session_id`, `prompt` | per-prompt recall in the `hookSpecificOutput` envelope |
| `recall_hook` | `prompt`, `session_id`, `cwd` | `UserPromptSubmit` envelope (Claude Code) |

Empty output is `{}` (or nothing, for `recall_hook`). Payloads sent as several concatenated JSON objects are merged.

## Tests

```bash
cd tests && ../.venv/bin/python -m pytest -q
```

The tests generate a small fake archive in a temp directory from invented transcripts (a fictional inventory system and fictional project codenames mixed into about 1,800 filler turns) and cover: volume splitting and `INDEX.md`, sid-prefix collisions, backfill refusing to shrink an archive, incremental indexing and deletions, the build lock, excluded ranges and private-topic turns, strong-name injection (Latin and re-joined Chinese), zero injection for small talk, once-per-session de-duplication, never recalling the current session, scoped-out directories (including `workspacePaths`), the OFF switch, identical timelines across host formats, the Gemini adapters returning the same recall text as the Claude hook, and the search CLI. 22 tests.

Latency, measured once on that sample data (about 1,900 chunks, Apple M5 Max, Python 3.12): the recall hook took a median of 264 ms wall-clock per call including interpreter start, 237 ms inside the hook, mostly loading the jieba dictionary and OpenCC. On a real archive the query part grows with the index; it was not measured here.

## Limitations and known noise

- Thresholds (`RARE_MAX`, `BM25_FLOOR`, entity ratios, ...) were tuned on one person's archive of roughly 50k chunks. On a small or very different archive they need adjusting (`"recall"` in the config). Very small indexes produce weak bm25 scores and may inject nothing at all.
- The stop list is a generic starting point. Every corpus has its own colloquial words that look rare; expect some false positives (a slang word, a mis-segmented pair of characters) until you extend it.
- Chinese name detection depends on jieba's dictionary with HMM off. A name that happens to be a common dictionary word is treated as common.
- Frequent names (hundreds of mentions) are only recalled from curated notes, never from raw dialogue.
- The archive parser understands Claude Code transcripts only. The private setup also archived Codex and Gemini sessions with separate parsers that are not included; the timeline can still read their raw JSONL if you list it under `timeline_raw_sources`.
- The search CLI needs ripgrep. Session-start output for Codex is budgeted in UTF-8 bytes, which approximates but is not a token count.
- POSIX only (`fcntl`, `SIGALRM`); not tested on Windows.

## What was removed for publication

Personal and domain-specific stop words, excluded ranges and private-topic patterns (now config, empty by default), all hard-coded paths and directory names, a geography/timezone module, a separate privacy-guard module, a cloud-inbox notifier, injection of another host's instruction file, a Codex index writer and a Gemini transcript backfill that depended on private parsers. The original tests used private fixtures and were rewritten with invented data.

## License

MIT, see `LICENSE`.
