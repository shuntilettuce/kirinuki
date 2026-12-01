"""どの場面を切り抜くか、どこからどこまで使うか、タイトルを、LLM に決めさせる。

既定は OpenCode 経由の DeepSeek V4.1 Flash。--model に claude-... を渡すと Claude API を使う。

感情の山だけで選ぶと、
- 何に驚いたのか分からない場面 (前振りが無い・画面を見ないと分からない) が選ばれる
- 近い時刻の山が別々の切り抜きになり、同じ場面が何度も出る
そこで、感情の山を多めに候補として拾い (本数の3倍)、候補ごとに山の前後3分のセリフ一覧を LLM に読ませて
- 1本のショートとして何の動画か (1文)。分からなければ低い点
- 単体で見て分かり、面白いかの点 (1〜10)
- どのセリフから始め、どこで終え、どれを抜くか (セリフの番号)
- タイトル (14字まで) と、その中で目立たせる語
- 書き起こしの聞き違いらしい語の正しい表記と読み (AmiVoice の単語登録に使う)
を答えさせる。点の高い順に、時刻が近すぎない物を本数だけ選ぶ。

字幕は LLM に書かせない。セリフは番号で選ぶだけで、字幕は配信で言ったこと (AmiVoice の書き起こし) のまま。
聞き違いは、LLM が挙げた語を AmiVoice に単語登録して送り直す (refine) ことで直す。直すのは AmiVoice で、LLM ではない。
返ってきた答えはここで確かめ (山のセリフを含む・順番どおり・長さの上限以内)、守れていない候補は使わない。

結果は <動画>.story.json に残し、refine と build は同じ選び方を使う (LLM を呼ぶのは story の時だけ)。

関数の流れ (kirinuki.cmd_story から):
  ask_all → 候補ごとに ask (3本ずつ同時)
    ask → listing でセリフ一覧を作り、LLM (_opencode か _claude) に聞き、check で答えを確かめる
  choose → 点の高い順に、時刻が離れた物を本数だけ選ぶ (chosen を立てる)
  save → story.json に書く。code_stamp でツールの中身のハッシュを付ける
build の時は (kirinuki.select から):
  load → apply で、選んだ候補の範囲・タイトル・型を切り抜きに当てはめる
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import highlight as hl

# 文脈を読んで範囲を選ぶだけなので、軽いモデルで足りる。--model で替えられる
# "提供元/モデル" なら OpenCode (opencode run) で、"claude-..." なら Claude API で呼ぶ
MODEL = "opencode-go/deepseek-v4.1-flash"
CONTEXT_MS = 180_000  # 山の前後に読ませる長さ
MIN_APART_MS = 120_000  # 選んだ切り抜き同士をこれ以上離す (同じ場面を2本にしない)
# 残すセリフの長さの合計の下限。これより短いと、前振りが入らず、何の場面か分からない
MIN_LEN_MS = 20_000
# 切り抜きにする LLM の点の下限。届かない候補は、本数に足りなくても使わない
# 公開する物は人が選ぶので、低めにして多めに出す
MIN_SCORE = 6

SYSTEM = """あなたは配信の切り抜きショート動画の編集者です。
配信のセリフ一覧 (音声認識の書き起こし) を読み、1本のショート動画にする範囲とタイトルを決めます。
ショートは何も考えずに流し見されます。最初の数秒で状況が分かり、山で笑えるか驚けて、すっきり終わる物が良い動画です。

決まり:
- 選べるのは一覧にあるセリフの番号だけです。セリフを書き換えたり、新しい言葉を足したりはしません。
- 「山」と書かれたセリフは必ず入れます。そこが動画の見せ場です。
- 始まりは、見る人が状況を分かる所にします。山の前に、何をしている場面か、何に反応しているのかが伝わる前振りを必ず入れます。
  見る人には画面の説明がありません。セリフだけで「何をしていて、何が起きて、どう反応したか」がつながる範囲にします。
- ゲームの台詞や文章を読み上げたセリフは、配信者の反応とつながる時だけ前振りに使います。つながらない読み上げは抜きます。
- 終わりは、山への反応や落ちがついた所にします。関係ない話題に移る前で切ります。
- 途中で抜いてよいのは、話の筋に関係ないセリフ (別の話題の独り言、関係ないコメント読み、言い直しなど) だけです。
- 残すセリフの長さの合計は、指定の範囲の秒数にします。短すぎると前振りが入らず、話が成り立ちません。
- 「強さ」は声の感情の強さ (大きいほど感情が出ている)、「気分」はその声の感情の種類です。参考にしてください。
- concept には、この切り抜きが何の動画かを1文で書きます (例: 「ホラーゲームで追いかけられて階段で叫ぶ」)。
- score は、ショート単体で見て状況が分かり、面白いかを 1〜10 で付けます。
  画面を見ないと何が起きたか分からない、セリフが聞き取れず意味が通らない、ただ騒いでいるだけ、なら低くします。
  7 以上は、画面を見ずにセリフだけで、前振りから山の理由と落ちまでが分かる時だけです。
  ゲームの台詞の読み上げが無いと話が分からない時は、6 以下にします。
- title はショートのタイトルです。14字以内。何が起きる動画か一目で分かり、見たくなる言葉にします。配信者の言葉を使ってもよいです。
  keyword は title の中で目立たせる語 (title に含まれる2〜5字) です。
- words には、書き起こしの中で聞き違いと思われる語の、正しい表記と読み (ひらがな) を入れます。
  配信のタイトル、ゲームの名前、前後の話から確かに分かる物だけにします (例: ゲームの登場人物の「ボリス」が「ポリス」と書かれていたら {"written": "ボリス", "reading": "ぼりす"})。
  分からなければ空にします。推測で語を作りません。
- 一覧の 💬 の行は視聴者のコメントです (番号は {c番号})。「読まれた→[番号]」は、配信者がそのセリフでコメントを読み上げたことを表します。
  comments には、切り抜きの中で配信者が読んだり答えたりしているコメントの番号を入れます (3つまで)。
  画面に出すと何に答えているのか分かるコメントだけにし、挨拶や関係ないコメントは入れません。無ければ空にします。
- style は見た目の型です。horror (ホラー・緊張する場面)、variety (盛り上がり・笑い)、zabuton (テンポの良い掛け合い・ツッコミ)、
  yuru (のんびりした雑談・ほっこり) から、場面に合う物を1つ選びます。
"""

STYLES = ["horror", "variety", "zabuton", "yuru"]


# ---------------------------------------------------------------------------
# LLM の答えの形
# ---------------------------------------------------------------------------

@dataclass
class Plan:
    """候補1本に対する LLM の答え。story.json の plans にこのまま入る。"""
    peak: int            # 山の時刻 (ms)。どの候補の計画かを照らし合わせる
    start_idx: int       # 最初に使うセリフの番号 (Utterance.idx)
    end_idx: int         # 最後に使うセリフの番号
    drop: list[int]      # 範囲の中で抜くセリフの番号
    reason: str          # この範囲にした理由 (LLM の説明。確かめる時に読む用)
    concept: str = ""
    score: float = 0.0
    title: str = ""
    keyword: str = ""
    words: list[dict] = field(default_factory=list)
    chosen: bool = True  # choose で切り抜きに選ばれたか
    style: str = ""
    emo: float = 0.0     # 感情の山の得点。LLM の点が同じ時に、どちらを先にするかに使う
    comments: list[int] = field(default_factory=list)  # 画面に出すコメントの番号


# LLM に返させる JSON の形。Claude API では構造化出力でこの形を強制する。
# OpenCode 経由では強制できないので、プロンプトにこの形を書き、ask で項目を確かめる
SCHEMA = {
    "type": "object",
    "properties": {
        "concept": {"type": "string", "description": "何の動画かを1文で"},
        "score": {"type": "integer", "description": "ショート単体で分かり、面白いか (1〜10)"},
        "start_idx": {"type": "integer", "description": "最初に使うセリフの番号"},
        "end_idx": {"type": "integer", "description": "最後に使うセリフの番号"},
        "drop": {"type": "array", "items": {"type": "integer"},
                 "description": "範囲の中で抜くセリフの番号。抜かないなら空"},
        "title": {"type": "string", "description": "ショートのタイトル (14字以内)"},
        "keyword": {"type": "string", "description": "title の中で目立たせる語"},
        "words": {"type": "array", "description": "聞き違いらしい語の正しい表記と読み。分からなければ空",
                  "items": {"type": "object", "properties": {
                      "written": {"type": "string"}, "reading": {"type": "string"}},
                      "required": ["written", "reading"], "additionalProperties": False}},
        "style": {"type": "string", "enum": STYLES, "description": "見た目の型"},
        "comments": {"type": "array", "items": {"type": "integer"},
                     "description": "画面に出すコメントの番号 (3つまで)。無ければ空"},
        "reason": {"type": "string", "description": "この範囲にした理由を1〜2文で"},
    },
    "required": ["concept", "score", "start_idx", "end_idx", "drop", "title", "keyword", "words", "style",
                 "comments", "reason"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# LLM に聞く
# ---------------------------------------------------------------------------

def _ts(ms: int) -> str:
    """ms を「1:23:45」の形にする。"""
    s = ms // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def listing(c: hl.Clip, utts: list[hl.Utterance], base, comments=()) -> tuple[str, list[hl.Utterance], hl.Utterance]:
    """山の前後 CONTEXT_MS のセリフを、番号・時刻・気分・強さ付きの一覧にする。コメントも時刻の順に挟む。"""
    near = [u for u in utts if u.end > c.peak - CONTEXT_MS and u.start < c.peak + CONTEXT_MS and u.text]
    peak_u = min(near, key=lambda u: 0 if u.start <= c.peak <= u.end else min(abs(u.start - c.peak),
                                                                              abs(u.end - c.peak)))
    rows = []
    for u in near:
        mood = hl.mood_of(u.emotion, base) if u.emotion else "plain"
        power = hl.intensity_of(u.emotion, base) if (u.emotion and base) else 0.0
        mark = " ★山" if u is peak_u else ""
        rows.append((u.start, f"[{u.idx}] {_ts(u.start)} 気分:{mood} 強さ:{power:.1f}{mark} {u.text}"))
    lo, hi = c.peak - CONTEXT_MS, c.peak + CONTEXT_MS
    for cm in comments:
        if lo <= cm.ms <= hi:
            read = f" (読まれた→[{cm.read_by}])" if cm.read_by >= 0 else ""
            rows.append((cm.ms, f"💬{{c{cm.idx}}} {_ts(cm.ms)} コメント: {cm.text}{read}"))
    rows.sort(key=lambda r: r[0])
    return "\n".join(r[1] for r in rows), near, peak_u


def ask(c: hl.Clip, utts: list[hl.Utterance], base, max_len_ms: int,
        model: str = MODEL, source_title: str = "", comments=()) -> tuple[Plan | None, str]:
    """LLM に1つの候補を評価させる。使えない答えなら (None, 理由)。"""
    text, near, peak_u = listing(c, utts, base, comments)
    prompt = ((f"配信のタイトル: {source_title}\n" if source_title else "")
              + f"山のセリフは [{peak_u.idx}] です。残すセリフの長さの合計は "
              f"{MIN_LEN_MS // 1000}〜{max_len_ms // 1000} 秒にしてください。\n"
              f"いま感情の山だけで決めた範囲は [{c.utterances[0].idx}]〜[{c.utterances[-1].idx}] です。\n\n"
              f"セリフ一覧:\n{text}")
    for attempt in range(2):
        try:
            if model.startswith("claude-"):
                raw = _claude(prompt, model)
            else:
                raw = _opencode(prompt, model)
            data = json.loads(raw)
            words = [{"written": str(w["written"]).strip(), "reading": str(w["reading"]).strip()}
                     for w in data.get("words", []) if isinstance(w, dict)]
            # AmiVoice の読みはひらがなだけ。それ以外は登録できないので外す
            words = [w for w in words if w["written"] and re.fullmatch(r"[ぁ-ゖー]+", w["reading"])]
            title = str(data.get("title", "")).strip()
            kw = str(data.get("keyword", "")).strip()
            plan = Plan(c.peak, int(data["start_idx"]), int(data["end_idx"]),
                        sorted({int(i) for i in data["drop"]}), str(data["reason"]),
                        concept=str(data.get("concept", "")), score=float(data.get("score", 0)),
                        title=title[:20], keyword=kw if kw and kw in title else "", words=words,
                        style=data.get("style") if data.get("style") in STYLES else "")
            # コメントは一覧に出した物で、使う範囲の少し前 (読まれるまでの遅れ) から範囲の終わりまでの物だけ
            by_idx = {u.idx: u for u in near}
            st = by_idx[plan.start_idx].start if plan.start_idx in by_idx else 0
            en = by_idx[plan.end_idx].end if plan.end_idx in by_idx else 0
            cms = {cm.idx: cm for cm in comments}
            plan.comments = [i for i in dict.fromkeys(int(x) for x in data.get("comments", []))
                             if i in cms and st - 60_000 <= cms[i].ms <= en][:3]
        except RuntimeError as e:
            return None, str(e)
        except (ValueError, KeyError, TypeError) as e:
            # OpenCode 経由では答えの形を強制できず、項目が抜ける事がある。1回だけ聞き直す
            if attempt == 1:
                return None, f"答えの形が違う ({type(e).__name__}: {e})"
            continue
        break
    ok, why = check(plan, near, peak_u, max_len_ms)
    return (plan if ok else None), why


def _claude(prompt: str, model: str) -> str:
    """Claude API。答えの形は構造化出力 (JSON スキーマ) で決める。"""
    import anthropic

    resp = anthropic.Anthropic().messages.create(
        model=model,
        max_tokens=16000,
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude が答えなかった (refusal)")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("答えが途中で切れた (max_tokens)")
    return next((b.text for b in resp.content if b.type == "text"), "")


def _opencode_exe() -> str:
    """opencode の本体。Windows の npm では opencode.ps1 が入口なので、中の opencode.exe を直に呼ぶ。"""
    exe = shutil.which("opencode.exe")
    if exe:
        return exe
    npm = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
    if npm.exists():
        return str(npm)
    found = shutil.which("opencode")
    if not found:
        raise RuntimeError("opencode が見つからない")
    return found


def _opencode(prompt: str, model: str, tries: int = 4) -> str:
    """並べて呼ぶと OpenCode の手元の DB が「database is locked」で失敗する事がある。少し待ってやり直す。"""
    import random
    import time
    for k in range(tries):
        try:
            return _opencode_once(prompt, model)
        except RuntimeError as e:
            if "database is locked" not in str(e) or k == tries - 1:
                raise
            time.sleep(2 + random.random() * 4)


def _opencode_once(prompt: str, model: str) -> str:
    """OpenCode の opencode run で呼ぶ。鍵は OpenCode が持っているので、こちらでは扱わない。
    opencode run はファイルを触れるエージェントなので、読むだけの plan エージェントにし、空の作業場所で動かす。"""
    message = (SYSTEM + "\nツールは使いません。答えは次の形の JSON だけを返します。説明やコードブロックは付けません。\n"
               + json.dumps(SCHEMA, ensure_ascii=False) + "\n\n" + prompt)
    with tempfile.TemporaryDirectory() as td:
        try:
            r = subprocess.run([_opencode_exe(), "run", "--pure", "--agent", "plan", "--dir", td, "-m", model,
                                "--format", "json", "--title", "kirinuki story", message],
                               # stdin を閉じておく。開いたまま渡すと、opencode run はそこから続きの入力を待って止まる
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                               timeout=300)
        except subprocess.TimeoutExpired:
            # 答えが来ない時は、この候補だけ使わない。ここで止まると、ほかの候補の評価まで失う
            raise RuntimeError("OpenCode が5分答えなかった") from None
    texts = []
    for line in r.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "error":
            msg = ev.get("error", {}).get("data", {}).get("message", "不明なエラー")
            raise RuntimeError(f"OpenCode のエラー: {msg[:200]}")
        if ev.get("type") == "text":
            texts.append(ev["part"].get("text", ""))
    out = "".join(texts)
    # コードブロックで囲まれたり、JSON の後に説明が続いたりする。最初の { から JSON 1つ分だけ読む
    i = out.find("{")
    if i < 0:
        raise RuntimeError(f"JSON が返らなかった: {out[:120]!r} {r.stderr[-200:]}")
    obj, _ = json.JSONDecoder().raw_decode(out[i:])
    return json.dumps(obj, ensure_ascii=False)


def check(plan: Plan, near: list[hl.Utterance], peak_u: hl.Utterance, max_len_ms: int) -> tuple[bool, str]:
    """答えが決まりを守っているか。守っていなければ使わない。"""
    ids = [u.idx for u in near]
    if plan.start_idx not in ids or plan.end_idx not in ids:
        return False, f"一覧に無い番号 ({plan.start_idx}〜{plan.end_idx})"
    if plan.start_idx > plan.end_idx:
        return False, "始まりが終わりより後"
    if not plan.start_idx <= peak_u.idx <= plan.end_idx or peak_u.idx in plan.drop:
        return False, "山のセリフが入っていない"
    kept = [u for u in near if plan.start_idx <= u.idx <= plan.end_idx and u.idx not in plan.drop]
    total = sum(u.end - u.start for u in kept)
    if total > max_len_ms * 1.1:  # 1割までは間を詰めれば収まる
        return False, f"長すぎる ({total / 1000:.0f} 秒)"
    if total < MIN_LEN_MS * 0.9:  # 下限も1割までは許す
        return False, f"短すぎる ({total / 1000:.0f} 秒)"
    return True, "ok"


def ask_all(clips, utts, base, max_len_ms, model=MODEL, source_title="", jobs=3, comments=()):
    """候補をまとめて評価する。返り値は [(候補, Plan | None, 理由)] で、候補の順のまま。"""
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futs = [pool.submit(ask, c, utts, base, max_len_ms, model, source_title, comments) for c in clips]
        # 1本終わるごとに出す。何分も何も出ないと、止まったように見える
        for k, _ in enumerate(as_completed(futs), 1):
            print(f"  評価 {k}/{len(futs)}", flush=True)
        return [(c, *f.result()) for c, f in zip(clips, futs)]


# ---------------------------------------------------------------------------
# 選ぶ・当てはめる
# ---------------------------------------------------------------------------

def choose(plans: list[Plan], utts: list[hl.Utterance], top: int) -> None:
    """点の高い順に、使う範囲が他と MIN_APART_MS 以上離れている物を top 本選ぶ (chosen を立てる)。
    点が MIN_SCORE に届かない物は選ばない。そのため top 本に足りない事がある。

    並べる順は (LLM の点, 感情の山の得点) の高い順。LLM の点は 1〜10 の整数で同点が多いので、
    同点の中では感情が強く出た方を先にする。この順は build --clip N の N の順にもなる。"""
    by_idx = {u.idx: u for u in utts}
    taken: list[tuple[int, int]] = []
    for p in sorted(plans, key=lambda p: (-p.score, -p.emo)):
        st, en = by_idx[p.start_idx].start, by_idx[p.end_idx].end
        p.chosen = p.score >= MIN_SCORE and len(taken) < top and all(en + MIN_APART_MS <= a or st >= b + MIN_APART_MS for a, b in taken)
        if p.chosen:
            taken.append((st, en))


def apply(clips: list[hl.Clip], utts: list[hl.Utterance], plans: list[Plan],
          comments=()) -> tuple[list[hl.Clip], list[str]]:
    """story.json で選んだ候補だけを、決めた範囲・タイトルにして返す。点の高い順。"""
    notes = []
    by_peak = {c.peak: c for c in clips}
    out = []
    for p in sorted((p for p in plans if p.chosen), key=lambda p: (-p.score, -p.emo)):
        c = by_peak.get(p.peak)
        if not c:
            continue
        kept = [u for u in utts if p.start_idx <= u.idx <= p.end_idx and u.idx not in p.drop]
        if not kept:
            continue
        c.utterances = kept
        c.start = max(0, kept[0].start - 300)  # 息継ぎの頭を少し残す
        c.end = kept[-1].end + 500
        c.title, c.keyword, c.concept, c.style = p.title, p.keyword, p.concept, p.style
        cms = {cm.idx: cm for cm in comments}
        c.comments = [cms[i] for i in p.comments if i in cms]
        out.append(c)
        notes.append(f"{_ts(c.peak)} 点 {p.score:.0f} 「{p.title}」 {p.concept}  [{p.start_idx}]〜[{p.end_idx}]"
                     + (f" から {len(p.drop)} 本抜く" if p.drop else ""))
    return out, notes


def words_of(plans: list[Plan]) -> list[dict]:
    """候補が挙げた、聞き違いを直すための単語 (重複なし)。選ばなかった候補の物も、同じ語が出るので使う。"""
    seen, out = set(), []
    for p in plans:
        for w in p.words:
            key = (w["written"], w["reading"])
            if key not in seen:
                seen.add(key)
                out.append(w)
    return out


# ---------------------------------------------------------------------------
# story.json の読み書き
# ---------------------------------------------------------------------------

# 候補の選び方・評価の仕方に関わるファイル。中身が変わったら、前の評価は使わない
CODE_FILES = ("highlight.py", "story.py", "chat.py", "kirinuki.py")


def code_stamp(model: str, max_len_ms: int = 0) -> str:
    """評価を作った時のツールの中身・モデル・長さの上限。どれかが変わると変わる。
    長さの上限は型 (template*.json) で決まり、LLM への指示に入るので、ハッシュに含める。"""
    import ast
    import hashlib
    h = hashlib.sha1(model.encode())
    if max_len_ms:
        h.update(f"max_len_ms={max_len_ms}".encode())
    for f in CODE_FILES:
        # コメントと説明文 (docstring) は見ない。説明を書き足しただけで評価が作り直しにならないように
        tree = ast.parse((Path(__file__).parent / f).read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            body = getattr(n, "body", None)
            if (isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and body
                    and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant)
                    and isinstance(body[0].value.value, str)):
                n.body = body[1:] or [ast.Pass()]
        h.update(ast.dump(tree).encode())
    return h.hexdigest()[:16]


def stale(path: Path, model: str, max_len_ms: int = 0) -> bool:
    """保存してある評価が、今のツール・モデル・長さの上限で作った物でなければ True。"""
    if not path.exists():
        return False
    d = json.loads(path.read_text(encoding="utf-8"))
    return not isinstance(d, dict) or d.get("code") != code_stamp(model, max_len_ms)


def save(path: Path, plans: list[Plan], candidates: int, source_title: str = "", source_url: str = "",
         model: str = MODEL, max_len_ms: int = 0) -> None:
    """評価を story.json に書く。candidates は LLM に見せた候補の数 (build で同じ候補を拾い直すのに使う)。"""
    path.write_text(json.dumps({"code": code_stamp(model, max_len_ms),
                                "candidates": candidates, "source_title": source_title, "source_url": source_url,
                                "plans": [p.__dict__ for p in plans]}, ensure_ascii=False, indent=1),
                    encoding="utf-8")


def load(path: Path) -> tuple[list[Plan], int]:
    """(計画, 候補の数)。無ければ ([], 0)。"""
    if not path.exists():
        return [], 0
    d = json.loads(path.read_text(encoding="utf-8"))
    return [Plan(**p) for p in d["plans"]], int(d.get("candidates", 0))
