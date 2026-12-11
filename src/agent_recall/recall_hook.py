#!/usr/bin/env python3
"""Recall layer · UserPromptSubmit hook (fully local, nothing leaves the machine).

For each user message: find the words that are "rare, but present in the archive"
(usually proper names), query the local FTS index, and inject 0-3 old snippets as
additionalContext, labelled as unverified leads.

Noise control: a stop list of colloquial / function words and AI model names;
hex / id-like tokens are not names; dictionary words only count when they are
concentrated in curated notes or extremely rare; a bm25 floor; and when nothing
is confident, nothing is injected (never padded to 3). Any error exits silently
and never blocks the user's message.

Switch:  touch <cache_dir>/OFF   disables recall and startup context
         rm    <cache_dir>/OFF   enables again
Debug:   echo '{"prompt":"what did we decide for Kestrelbay","cwd":"/tmp","session_id":"x"}' \
           | python -m agent_recall.recall_hook --debug
"""
import json
import os
import re
import signal
import sqlite3
import sys
import time

from .config import CONFIG
from .privacy import disabled, forbidden, safe_path, same_session, session_id, source_session

HOME = os.path.expanduser("~")
CACHE = str(CONFIG['cache_dir'])
DB = os.path.join(CACHE, "index.sqlite")
LOG = os.path.join(CACHE, "hook.log")
STATE_DIR = CACHE

# Thresholds were tuned on an archive of roughly 50k chunks. Any of them can be
# overridden through config "recall": {"BM25_FLOOR": -5.0, ...}.
RARE_MAX = 150        # non-dictionary candidates (Latin words / joined single chars): df <= this is "rare"
DICT_RARE_MAX = 25    # dictionary words that also appear in curated notes
DICT_STRICT_MAX = 8   # dictionary words absent from curated notes must be this rare
ENTITY_DF_MAX = 3000  # frequent names: only recalled from curated notes
ENTITY_MEM_MIN, ENTITY_MEM_MAX = 3, 40
ENTITY_RATIO = 0.022  # notes are ~1.7% of chunks; a name must be clearly over-represented there
COHESION_SINGLE = 0.08  # phrase count / min component df, all-single-char windows
COHESION_MIXED = 0.30   # windows that contain a two-char word
L2_ONLY_DF_MAX = 15   # rare names that appear only in dialogue (never in notes) still count if df <= this
L2_ONLY_ITEMS = 2     # at most 2 snippets when only such names triggered
NAME_TAGS = {"nr", "nrt", "nrfg", "ns", "nt", "nz"}  # jieba POS tags for person/place/org/other names
PHRASE_MIN_DF = 3     # phrases glued from single chars with df 1-2 are mostly cross-boundary junk
BM25_FLOOR = -6.0     # more negative = more relevant; anything weaker is not injected
MAX_TERMS = 4
MAX_ITEMS = 3
SNIPPET = 220
MIN_PROMPT = 4
globals().update({k: v for k, v in CONFIG['recall'].items() if k.isupper()})
# Files that describe the hook itself (full of example names) should never be recalled.
SELF_SKIP = CONFIG['recall_skip_files']

EN_STOP = set("""the and for that this with you are not but have from what when how why can will
just like was were been they them then than there here about into out your our its his her
claude codex code file files http https www com png jpg pdf md txt json image
game games play player lol lmao omg okay yes nope yeah ohno oops bug bugs fix
test demo app api pro max mini plus new old top best good bad fine nice cool sorry thanks
mac macbook iphone ipad windows chrome google github reddit youtube steam online offline
update version model models prompt token tokens agent agents skill skills hook hooks
pasted content analyzed bro dude guys""".split())

# AI model names are small talk, not archive leads (opus5 / gpt5 / sonnet4 ...)
MODEL_RE = re.compile(r"^(gpt|chatgpt|opus|sonnet|haiku|fable|claude|gemini|kimi|qwen|deepseek|llama|glm|grok|"
                      r"mistral|o[1-9]|codex|cursor|copilot|doubao|ernie|yi)[-_.]?[0-9a-z.]*$")
# Pasted ids / short hashes / part numbers (cef5, bff4, l801) are not names
IDISH_RE = re.compile(r"^(?=.*\d)[0-9a-z]{2,8}$")

# Colloquial words, interjections, function words and generic verbs/adjectives
# (Simplified; the query is normalised before lookup). Extend per corpus via config if needed.
COLLOQ_STOP = set("""
咋样 怎么样 咋 咋整 咋办 啥样 干嘛 干啥 为啥 怎么回事 怎么办 咋回事 啥意思 什么样 这样 那样
不少 好多 很多 太多 一堆 一大堆 一波 一套 一下 一点 一些
哈哈 哈哈哈 呵呵 嘿嘿 嘻嘻 嗯嗯 啊啊 哦哦 噢 哎 唉 哇 呜呜 我靠 我去
离谱 抽象 难受 没事 好看 好玩 好吃 好用 难看 难玩 东西 玩意 玩意儿 整个 这种 那种 各种 某种
估计 感觉 觉得 认为 以为 反正 毕竟 顺带 顺便 其实 确实 的确 真的 真是 果然 居然 竟然 简直 根本
就是 还是 但是 不过 而且 然后 所以 因为 虽然 如果 要是 假设 比如 例如 好比 就像 类似 一样
头大 头疼 头痛 无语 摸鱼 躺平 内卷 破防 下头 上头 尴尬 心累 累死 烦死 笑死 吓死
算了 拉倒 得了 行吧 好吧 对吧 是吧 好的 明白 知道 了解 晓得 懂了 不懂 不知道 不清楚
差不多 差点 好像 似乎 大概 大概率 可能 也许 或许 应该 肯定 一定 绝对 必须 需要 想要 打算
厉害 爽 惨 坑 恶心 讨厌 喜欢 开心 伤心 生气 害怕 担心 放心
一直 一会 一会儿 一下子 马上 立刻 赶紧 刚才 刚刚 以后 以前 之前 之后 后来 现在 今天 明天 昨天
左边 右边 前面 后面 上面 下面 里面 外面 旁边 那边 这边
吐槽 抱怨 吵架
重磅 登场 发售 爆料 官宣 热搜 刷屏 出圈 翻车
真不错 还行 一般 普通 正常 奇怪 神奇 搞笑 好笑 可笑 可怕 吓人 夸张 过分
有意思 没意思 有道理 没道理 无所谓 不在乎 不至于 至于 何必 何况 难道 莫非 万一 只要 只是 不是
日常生活
""".split())

# Colloquial prefixes: joined single chars starting with these are not names
COLLOQ_PREFIX = set("挺真好太超巨贼蛮老特很")

# Function characters and pronouns break the "join adjacent single chars" logic
STOP_CHARS = set("的了吗呢吧啊呀哦嗯是在有和跟与或也就都还又很太更最不没别我你他她它们这那哪谁啥么个只被把给让向从到对于为以而但却则若如因所其之者何怎多少几些每各某另再才刚已曾将要会能可该得地着过去来上下里外前后中内间时候说看想做用请问真动")

DEBUG = "--debug" in sys.argv


def log_line(sid8, t0, terms, n, reason, extra=""):
    try:
        with open(LOG, "a") as f:
            f.write("%s sid=%s terms=%s items=%d %dms reason=%s%s\n" % (
                time.strftime("%m-%d %H:%M:%S"), sid8, ",".join(terms), n,
                (time.time() - t0) * 1000, reason, (" " + extra) if extra else ""))
    except Exception:
        pass


def bail(msg=""):
    if DEBUG and msg:
        print("[skip]", msg, file=sys.stderr)
    sys.exit(0)


def main():
    t0 = time.time()
    signal.signal(signal.SIGALRM, lambda *_: sys.exit(0))
    signal.alarm(3)  # hard timeout: better no injection than a slow conversation

    try:
        data = json.load(sys.stdin)
    except Exception:
        bail("bad stdin")
    prompt = (data.get("prompt") or "").strip()
    sid = (session_id(data) or "nosession")[:128]
    sid8 = sid[:8]

    if disabled(data):
        bail("OFF flag or scoped-out cwd")
    if not os.path.exists(DB):
        bail("no index")
    if forbidden(prompt):
        bail("private-topic query")
    if len(prompt) < MIN_PROMPT or prompt.startswith("/"):
        bail("short or slash")
    # Background task notifications / system reminders are not the user talking;
    # rare words in a sub-agent report would pull in a pile of noise.
    if "<task-notification>" in prompt or prompt.startswith("<system-reminder>"):
        bail("system notification, not a user prompt")
    from .refresh_context import user_text
    prompt = user_text(prompt)
    prompt = re.sub(r"\[Image[^\]]*\]", " ", prompt)
    prompt = re.sub(r"<pasted_content[^>]*>", " ", prompt)[:1500]  # only the first 1500 chars of long pastes

    from .build_index import seg  # query and index share one normaliser + tokenizer

    toks = seg(prompt)
    import jieba
    FREQ = jieba.dt.FREQ
    c = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)

    def df(term):
        r = c.execute("select doc from vocab where term=?", (term,)).fetchone()
        return r[0] if r else 0

    _dict = []

    def dict_tag(w):
        """POS tag of a word in jieba's dict.txt ("word freq tag"); only called for a few candidates."""
        try:
            if not _dict:
                _dict.append(b"\n" + jieba.dt.get_dict_file().read())
            b = _dict[0]
            i = b.find(b"\n" + w.encode() + b" ")
            return b[i + 1:b.find(b"\n", i + 1)].decode().split()[-1] if i >= 0 else ""
        except Exception:
            return ""

    def mem_hits(q):
        return c.execute("select count(*) from fts join chunks on chunks.id = fts.rowid "
                         "where fts match ? and chunks.label = 'memory'", (q,)).fetchone()[0]

    # cands: term -> dict(n=df, q=fts phrase, kind, mem)
    cands, entities, dropped = {}, {}, []
    for t in toks:
        if t.isdigit() or t in EN_STOP or t in COLLOQ_STOP:
            if t in COLLOQ_STOP:
                dropped.append(t)
            continue
        is_cjk = bool(re.search(r"[一-鿿]", t))
        if (is_cjk and len(t) < 2) or (not is_cjk and len(t) < 3):
            continue
        if not is_cjk and (MODEL_RE.match(t) or IDISH_RE.match(t) or re.fullmatch(r"(.)\1+", t)):
            dropped.append(t)
            continue
        n = df(t)
        if n < 1:
            continue
        q = '"%s"' % t.replace('"', "")
        in_dict = is_cjk and t in FREQ  # Latin words are always treated as name candidates
        if not in_dict:
            if n <= RARE_MAX:
                cands[t] = dict(n=n, q=q, kind="latin" if not is_cjk else "oov", mem=mem_hits(q))
            elif n <= ENTITY_DF_MAX:
                m = mem_hits(q)
                if ENTITY_MEM_MIN <= m <= ENTITY_MEM_MAX and m >= ENTITY_RATIO * n:
                    entities[t] = dict(n=n, q=q, kind="entity", mem=m)
            continue
        if n > ENTITY_DF_MAX:
            continue
        m = mem_hits(q) if n <= ENTITY_DF_MAX else 0
        if n <= DICT_STRICT_MAX and 2 <= len(t) <= 3 and FREQ.get(t, 99) <= 50 and dict_tag(t) in NAME_TAGS:
            cands[t] = dict(n=n, q=q, kind="dict-name", mem=m)  # rare person / place names from the dictionary
        elif n <= DICT_RARE_MAX and m >= 1:
            cands[t] = dict(n=n, q=q, kind="dict+mem", mem=m)
        elif n <= DICT_STRICT_MAX:
            cands[t] = dict(n=n, q=q, kind="dict", mem=m)
        elif len(t) >= 3 and ENTITY_MEM_MIN <= m <= ENTITY_MEM_MAX and m >= ENTITY_RATIO * n:
            # frequent 3+ char dictionary words that are concentrated in notes: treat as entities
            entities[t] = dict(n=n, q=q, kind="entity", mem=m)
        elif n <= DICT_RARE_MAX:
            dropped.append(t + "~df%d" % n)
    # Candidate source two: names jieba does not know are split into single characters.
    # Re-join windows of 2-3 adjacent tokens and query them as phrases. A window must contain
    # at least one single char; longer windows win and overlapping shorter ones are skipped.
    # Query count is capped to protect latency. Eligible tokens: non-function single chars,
    # or two-char words that are themselves uncommon (df <= 300); common words break the window.
    seq = [t if (re.fullmatch(r"[一-鿿]+", t) and t not in STOP_CHARS and t not in COLLOQ_STOP
                 and (len(t) == 1 or (len(t) == 2 and df(t) <= 300))) else None for t in toks]
    wins = []
    for i in range(len(seq)):
        for w in (3, 2):
            part = seq[i:i + w]
            if len(part) < w or None in part or not any(len(x) == 1 for x in part):
                continue
            txt = "".join(part)
            if 2 <= len(txt) <= 5 and txt not in COLLOQ_STOP and txt[0] not in COLLOQ_PREFIX:
                wins.append((i, w, part, txt))
    wins.sort(key=lambda x: (0 if all(len(y) == 1 for y in x[2]) else 1, -len(x[3]), x[0]))
    taken, nq = set(), 0
    for i, w, part, txt in wins:
        span = set(range(i, i + w))
        if span & taken or txt in cands or nq >= 30:
            continue
        nq += 1
        phrase = '"%s"' % " ".join(part)
        n = c.execute("select count(*) from fts where fts match ?", (phrase,)).fetchone()[0]
        # Cohesion: for a real name, its rarest component mostly occurs inside this phrase.
        # Windows glued across word boundaries occur far less often than their components.
        coh_min = COHESION_SINGLE if all(len(x) == 1 for x in part) else COHESION_MIXED
        if n < 1 or n < coh_min * min(df(x) for x in part):
            continue
        single = all(len(x) == 1 for x in part)
        if (1 if single else PHRASE_MIN_DF) <= n <= RARE_MAX:
            cands[txt] = dict(n=n, q=phrase, kind="phrase", mem=mem_hits(phrase), single=single)
            taken |= span
        elif RARE_MAX < n <= ENTITY_DF_MAX:
            m = mem_hits(phrase)
            if m >= ENTITY_MEM_MIN and m <= ENTITY_MEM_MAX and m >= ENTITY_RATIO * n:
                entities[txt] = dict(n=n, q=phrase, kind="entity", mem=m)
                taken |= span

    # Terms already injected in this session are not injected again.
    state_path = os.path.join(STATE_DIR, "session-%s.json" % re.sub(r"[^\w-]", "_", sid))
    try:
        state = json.load(open(state_path))
    except Exception:
        state = {"terms": [], "chunks": []}
    generation = c.execute("SELECT value FROM meta WHERE key='generation'").fetchone()
    generation = generation[0] if generation else ""
    if state.get('generation') != generation:
        state = {"terms": [], "chunks": [], "generation": generation}
    fresh = {k: v for k, v in cands.items() if k not in state["terms"]}
    fresh_ent = {k: v for k, v in entities.items() if k not in state["terms"] and k not in fresh}

    # Strong vs weak. Strong: Latin names (>= 4 letters, or 3 letters and present in notes),
    # joined phrases present in notes, dictionary words concentrated in notes (>= 4 chunks or
    # >= 20% of their occurrences). Only strong terms are queried; no strong term -> no injection.
    # Exception: dialogue-only rare names (zero note hits, df <= 15) also count as strong, but
    # when they are the only trigger at most 2 snippets are injected, still subject to the bm25 floor.
    def l2_only(k, v):
        """Rare name seen only in dialogue, never promoted into curated notes."""
        if v["mem"] >= 1 or v["n"] > L2_ONLY_DF_MAX:
            return False
        return ((v["kind"] == "latin" and len(k) >= 4) or
                (v["kind"] == "phrase" and v.get("single") and len(k) >= 2 and v["n"] >= PHRASE_MIN_DF) or
                v["kind"] == "dict-name")

    def is_strong(k, v):
        if l2_only(k, v):
            return True
        if v["kind"] == "latin":
            return v["n"] >= 3 and (len(k) >= 4 or v["mem"] >= 1)
        if v["kind"] in ("phrase", "oov"):
            return v["mem"] >= 1 or (len(k) >= 4 and v["n"] <= 60)  # rare 4+ char joined phrases are usually names
        if len(k) >= 4 and v["mem"] < 3:  # four-character idioms
            return False
        return v["mem"] >= 4 or (v["mem"] >= 2 and v["mem"] >= 0.2 * v["n"])
    strong = [k for k, v in fresh.items() if is_strong(k, v)]
    weak = [k for k, v in fresh.items() if k not in strong]
    if weak:
        dropped += [k + "~weak" for k in weak]
    fresh = {k: fresh[k] for k in strong}

    if not fresh and not fresh_ent:
        log_dbg = "cands=%s ent=%s dropped=%s" % (list(cands), list(entities), dropped)
        if cands or entities:
            log_line(sid8, t0, [], 0, "low_confidence", "cands=%s" % ",".join(list(cands) + list(entities)))
        bail("no confident terms; " + log_dbg)

    items, used_sources, terms = [], set(), []

    def fetch(match, mem_only, limit_items):
        sql = ("select chunks.id, path, label, line, role, raw, bm25(fts) as s "
               "from fts join chunks on chunks.id = fts.rowid where fts match ? %s order by s limit 40"
               % ("and chunks.label = 'memory'" if mem_only else ""))
        got = []
        for cid, path, label, line, role, raw, score in c.execute(sql, (match,)).fetchall():
            if same_session(path, sid) or not safe_path(path) or forbidden(raw) or os.path.basename(path) in SELF_SKIP:
                continue
            identity = source_session(path) or path
            if cid in state["chunks"] or identity in used_sources:
                continue
            if score > BM25_FLOOR:  # relevance floor
                continue
            used_sources.add(identity)
            got.append((label, path, line, role, raw, score, cid))
            if len(got) >= limit_items:
                break
        return got

    if fresh:
        picked = sorted(fresh.items(), key=lambda kv: (0 if kv[0] in strong else 1, kv[1]["n"]))[:MAX_TERMS]
        terms = [k for k, _ in picked]
        cap = L2_ONLY_ITEMS if all(l2_only(k, fresh[k]) for k in fresh) else MAX_ITEMS
        got = fetch(" OR ".join(v["q"] for _, v in picked), False, 40)
        got.sort(key=lambda x: (0 if x[0] == "memory" else 1, x[5]))  # curated notes first, then bm25
        items += got[:cap]
    if fresh_ent and len(items) < MAX_ITEMS:
        ent = sorted(fresh_ent.items(), key=lambda kv: kv[1]["mem"])[:2]
        got = fetch(" OR ".join(v["q"] for _, v in ent), True, MAX_ITEMS - len(items))
        if got:
            terms += [k for k, _ in ent]
            items += got[:min(2, MAX_ITEMS - len(items))]
    items = items[:MAX_ITEMS]
    if not items:
        log_line(sid8, t0, terms, 0, "below_floor", "cands=%s" % ",".join(list(fresh) + list(fresh_ent)))
        bail("no hits above bm25 floor; terms=%s" % terms)

    from .build_index import norm

    def snippet(raw):
        flat = re.sub(r"\s+", " ", raw)
        low = norm(flat)
        pos = min([low.find(t) for t in terms if low.find(t) >= 0] or [0])
        a = max(0, pos - 60)
        s = flat[a:a + SNIPPET]
        return ("…" if a > 0 else "") + s + ("…" if a + SNIPPET < len(flat) else "")

    lines = ["[Archive recall · unverified] Old snippets from the local archive related to \"%s\" in this message. "
             "Treat them as leads only: re-open the source file before quoting them or stating what was said. "
             "Excluded ranges and scoped-out directories are never recalled." % ", ".join(terms)]
    for label, path, line, role, raw, _, _cid in items:
        who = "notes" if role == "memory" else ("%s said" % role if role != "note" else "note")
        lines.append("- %s:%d (%s) %s" % (path.replace(HOME, "~"), line, who, snippet(raw)))
    ctx = "\n".join(lines)

    state["terms"] += terms
    state["chunks"] += [it[6] for it in items]
    try:
        json.dump(state, open(state_path, "w"), ensure_ascii=False)
    except Exception:
        pass
    kinds = ",".join("%s:%s/df%d/m%d" % (k, v["kind"], v["n"], v["mem"])
                     for k, v in list(fresh.items()) + list(fresh_ent.items()) if k in terms)
    log_line(sid8, t0, terms, len(items), "inject",
             "kinds=%s scores=%s" % (kinds, ",".join("%.1f" % it[5] for it in items)))

    if DEBUG:
        print(ctx)
        print("[%.0f ms] %s" % ((time.time() - t0) * 1000, kinds), file=sys.stderr)
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                             "additionalContext": ctx}}, ensure_ascii=False))


def run():
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        if DEBUG:
            raise
        sys.exit(0)


if __name__ == "__main__":
    run()
