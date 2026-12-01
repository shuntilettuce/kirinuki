"""配信アーカイブから、感情の緩急で切り抜きを選び、AviUtl2 のプロジェクト (.aup2) に書き出す。

このファイルはコマンドの入口。中身の処理はほかのファイルに分けてある:
  highlight.py  感情の値から山を探す (どこが盛り上がったか)
  chat.py       チャットのリプレイを読み、配信者が読み上げたコメントを探す
  story.py      山の前後のセリフを LLM に読ませ、範囲・タイトル・型を決めさせる
  amivoice.py   AmiVoice API に音声を送る
  exo.py        切り抜きを .exo (タイムライン) に組み立てる。字幕・演出・効果音・音量
  aup2.py       .exo を AviUtl2 の .aup2 に置き換える

流れ:
  1. recognize: 配信を丸ごと AmiVoice に送る。山を探すための1回目
  2. story:     山の前後のセリフを LLM に読ませ、話の流れが自然になる範囲に決め直す (省いてもよい)
  3. refine:    切り抜きに入ったセリフを1本ずつ切って送り直し、セリフごとの感情を取る
  4. build:     .exo と AviUtl2 の .aup2 を作る。字幕・演出・効果音はセリフごとの感情で決める

ファイルの置き場所 (配信.mp4 の横に、同じ名前で並ぶ):
  配信.amivoice.json   1回目の結果 (書き起こし + 感情の値)
  配信.live_chat.json  チャットのリプレイ (あれば)
  配信.story.json      LLM の評価と、選んだ切り抜き
  配信.lines/          refine で取り直したセリフごとの結果 (00123.json のようにセリフの番号で)
  <--out>.exo/.aup2    書き出した切り抜き。.description.txt (概要欄の下書き)・.csv・.score.tsv も並ぶ

  python kirinuki.py recognize 配信.mp4
  python kirinuki.py story 配信.mp4              # <配信>.story.json に残る
  python kirinuki.py refine 配信.mp4 --dry-run   # 使う時間を先に見る
  python kirinuki.py refine 配信.mp4
  python kirinuki.py build 配信.mp4 --se-dir se

refine と build には同じ選び方の引数 (--top など) を渡す。違うと、取り直していない
セリフが切り抜きに入る。その分は1回目の値で代わりにし、一覧の「取り直し」列が空になる。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
from pathlib import Path

import numpy as np

import exo
import highlight as hl

MIN_LINE_MS = 2000  # 感情の値は約2秒ごとに出るので、これより短いと空になりやすい


# ---------------------------------------------------------------------------
# 小さな道具
# ---------------------------------------------------------------------------

def probe(media: Path) -> tuple[int, int, int, int]:
    """動画の (幅, 高さ, フレームレートの分子, 分母)。30000/1001 のような値をそのまま扱うため分数で返す。"""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,r_frame_rate", "-of", "json", str(media)],
        check=True, capture_output=True, text=True).stdout
    s = json.loads(out)["streams"][0]
    fr = Fraction(s["r_frame_rate"])
    return int(s["width"]), int(s["height"]), fr.numerator, fr.denominator


def duration_ms(path: Path) -> int:
    """音声・動画ファイルの長さ (ms)。効果音の長さを測るのに使う。"""
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(path)],
                         check=True, capture_output=True, text=True).stdout
    return int(float(out) * 1000)


def audio_only(media: Path) -> Path:
    """動画から音だけを抜き出したファイル (<動画>.m4a)。AviUtl2 の音声オブジェクトはこれを読む
    (exo.Builder の audio_file の説明を参照)。音はそのまま写すので、すぐ終わり、音も変わらない。"""
    out = media.with_suffix(".m4a")
    if out.exists() and out.stat().st_mtime >= media.stat().st_mtime:
        return out
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(media), "-vn", "-c:a", "copy", str(out)],
                       capture_output=True)
    if r.returncode != 0:
        # 音が AAC でない時 (webm の Opus など) は、そのまま m4a に入らないので AAC にする
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(media), "-vn", "-c:a", "aac",
                        "-b:a", "192k", str(out)], check=True)
    return out


def fmt(ms: int) -> str:
    """ms を「1:23:45」の形にする。"""
    s = ms // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def first_json(a) -> Path:
    """1回目の結果の場所。"""
    return a.json or a.media.with_suffix(".amivoice.json")


def lines_dir(a) -> Path:
    """refine で取り直したセリフを、1本ずつ置くフォルダ。"""
    return a.media.with_suffix(".lines")


def story_json(a) -> Path:
    """LLM の評価の置き場所。"""
    return a.media.with_suffix(".story.json")


# ---------------------------------------------------------------------------
# 切り抜きを選ぶ (story・refine・build の全部がここを通る)
# ---------------------------------------------------------------------------

def select(a, use_story: bool = True):
    """1回目の結果から切り抜きを選び、story.json があれば範囲を差し替え、
    取り直したセリフの値があれば差し替える。

    返り値は (切り抜き, 感情の窓, 窓ごとの得点, 配信全体の基準値, 全セリフ)。
    use_story=False は story 自身が候補を作る時。LLM の評価をまだ使わず、感情の山だけで候補を出す。"""
    # 1. 1回目の結果を読み、約2秒ごとの感情の窓と、セリフ (発話) に分ける
    result = json.loads(first_json(a).read_text(encoding="utf-8"))
    windows = hl.parse_sentiment(result)
    utts = hl.parse_utterances(result)
    if not windows:
        raise SystemExit("感情の値が空。音量が小さすぎるか、sentimentAnalysis=True で送っていない")
    # 2. 窓ごとに「前後90秒と比べてどれだけ跳ねたか」の得点を付け、セリフにも感情を割り振る
    scores = hl.score_windows(windows, baseline_ms=a.baseline * 1000)
    hl.attach_emotion(utts, windows)
    base = hl.baseline_stats(windows)
    a.tpl = load_template(a.template, a.format)
    a.story_notes = []
    # 3. LLM の評価 (story.json) があれば読む。候補の数は評価した時の数に合わせる
    plans, n_cand = [], 0
    if use_story and not getattr(a, "no_story", False):
        import story
        plans, n_cand = story.load(story_json(a))
        if plans:
            # タイトル・URL を今回渡していなければ、評価した時に渡した物を使う
            meta = json.loads(story_json(a).read_text(encoding="utf-8"))
            a.source_title = a.source_title or meta.get("source_title")
            a.source_url = a.source_url or meta.get("source_url")
    # 4. 得点の山を拾い、山の前後をセリフの切れ目まで広げて候補にする
    top = n_cand or candidates_of(a, use_story)
    clips = hl.pick_clips(utts, windows, scores, top=top, pre_ms=a.pre * 1000,
                          post_ms=a.post * 1000, threshold_sigma=a.sigma,
                          max_len_ms=a.tpl["clip"]["max_ms"], base=base)
    # 配信のコメント。候補は感情の山だけにし、コメントは切り抜きの中の札にだけ使う
    import chat
    a.comments = chat.load(chat.path_of(a.media))
    if a.comments:
        chat.find_read(a.comments, utts)
    # 5. LLM が選んだ物だけを残し、範囲・タイトル・型を LLM の答えに差し替える
    if plans:
        clips, a.story_notes = story.apply(clips, utts, plans, a.comments)
    # 6. refine で取り直したセリフがあれば、感情の値と書き起こしを差し替える
    d = lines_dir(a)
    for c in clips:
        for u in c.utterances:
            f = d / f"{u.idx:05d}.json"
            if f.exists():
                j = json.loads(f.read_text(encoding="utf-8"))
                ws = hl.parse_sentiment({"sentiment_analysis": {"segments": j["segments"]}})
                if ws:
                    u.windows = ws
                    u.emotion = hl.average_windows(ws)
                    u.refined = True
                # 単語登録をして聞き直した書き起こしから、登録した語の所だけを差し替える
                if j.get("tokens") and j.get("words") and u.tokens:
                    u.tokens = merge_words(u.tokens, [tuple(t) for t in j["tokens"]], j["words"])
                    u.text = "".join(t[0] for t in u.tokens)
    return clips, windows, scores, base, utts


def merge_words(old: list[tuple], new: list[tuple], words: list[dict]) -> list[tuple]:
    """1回目の書き起こしのうち、聞き直しで登録した語が出た所だけを差し替える。
    セリフ1本だけを送り直すと前後の文脈が無く、ほかの所はかえって崩れる事がある。"""
    names = [w["written"] for w in words]
    out = list(old)
    for t in new:
        if not any(n in t[0] for n in names):
            continue
        # 時間の半分以上が重なる語だけを置き換える (前後の「ついに」「が」まで消さない)
        def covered(o):
            ov = min(o[2], t[2]) - max(o[1], t[1])
            return o[0] not in "。、！？!?" and ov > 0 and ov >= (o[2] - o[1]) * 0.5
        hit = [i for i, o in enumerate(out) if covered(o)]
        if not hit or "".join(out[i][0] for i in hit) == t[0]:
            continue
        out = out[:hit[0]] + [t] + out[hit[-1] + 1:]
    return out


def candidates_of(a, use_story: bool) -> int:
    """story で LLM に見せる候補の数。選ぶ本数の3倍 (story を使わない時は本数そのまま)。"""
    return a.top * 3 if use_story and not getattr(a, "no_story", False) else a.top


def line_span(u: hl.Utterance, utts: list[hl.Utterance]) -> tuple[int, int]:
    """セリフを切る範囲。2秒に届かない時は、前後のセリフに食い込まない所まで無音側に広げる。"""
    st, en = u.start - 150, u.end + 150
    lack = MIN_LINE_MS - (en - st)
    if lack > 0:
        prev_end = utts[u.idx - 1].end if u.idx > 0 else 0
        next_start = utts[u.idx + 1].start if u.idx + 1 < len(utts) else en + lack
        st = max(prev_end, st - lack // 2)
        en = min(next_start, st + MIN_LINE_MS)
    return max(0, st), en


# ---------------------------------------------------------------------------
# コマンド: recognize / story / refine
# ---------------------------------------------------------------------------

def cmd_recognize(a):
    """配信を丸ごと AmiVoice に送り、1回目の結果を保存する。"""
    import amivoice
    out = first_json(a)
    amivoice.recognize(a.media, out, api=a.api, engine=a.engine, diarization=a.diarization)
    print(f"保存: {out}")


def cmd_story(a):
    """感情の山を候補にして LLM に評価させ、切り抜く場面を決めて story.json に残す。
    前に評価した候補は使い回す。ツールかモデルが変わっていたら全部評価し直す。"""
    import story
    # 候補は感情の山だけで、選ぶ本数の3倍拾う
    wanted, n_cand = a.top, a.top * 3
    a.top = n_cand
    clips, _, _, base, utts = select(a, use_story=False)
    a.top = wanted
    # 型の長さの上限はタイムラインの長さ。速く再生する分、元の配信では長く使える
    max_len = int(a.tpl["clip"]["max_ms"] * a.tpl.get("speed", 1.0))
    # ツール・モデル・長さの上限が前の評価の時から変わっていたら、前の評価は捨てて全部評価し直す
    if not a.redo and story.stale(story_json(a), a.model, max_len):
        print("前の評価は今のツールや型で作った物ではないので、全部評価し直す")
        a.redo = True
    old = {} if a.redo else {p.peak: p for p in story.load(story_json(a))[0]}
    todo = [c for c in clips if c.peak not in old]
    print(f"候補 {len(clips)} 本 (前に評価した物 {len(clips) - len(todo)} 本)。{a.model} で評価する")
    plans = [old[c.peak] for c in clips if c.peak in old]
    read = [cm for cm in a.comments if cm.read_by >= 0]
    if a.comments:
        print(f"コメント {len(a.comments)} 件 (読み上げたもの {len(read)} 件)")
    for c, plan, why in story.ask_all(todo, utts, base, max_len, model=a.model,
                                      source_title=a.source_title or "", comments=a.comments):
        if plan:
            plans.append(plan)
        else:
            print(f"  {fmt(c.peak)} の候補は使わない ({why})")
    emo = {c.peak: c.score for c in clips}
    for p in plans:
        p.emo = emo.get(p.peak, p.emo)
    # LLM の点の高い順に、範囲が重ならない物を top 本選ぶ。点が足りない物は選ばない
    story.choose(plans, utts, a.top)
    for p in sorted(plans, key=lambda p: (-p.score, -p.emo)):
        mark = "◎" if p.chosen else "  "
        print(f"{mark} {fmt(p.peak)} 点 {p.score:.0f} {p.style:7s} 「{p.title}」 {p.concept}"
              + (f"  コメント {len(p.comments)} 件" if p.comments else ""))
    # タイトル・URL を今回渡していなければ、前に渡した物を残す
    meta = json.loads(story_json(a).read_text(encoding="utf-8")) if story_json(a).exists() else {}
    story.save(story_json(a), plans, n_cand, a.source_title or meta.get("source_title", ""),
               a.source_url or meta.get("source_url", ""), model=a.model, max_len_ms=max_len)
    words = story.words_of(plans)
    if words:
        print("聞き違いを直す単語登録: " + ", ".join(f"{w['written']} ({w['reading']})" for w in words))
    print(f"保存: {story_json(a)} (◎ が切り抜きになる。refine と build は同じ --top で)")


def cmd_refine(a):
    """選んだ切り抜きのセリフを1本ずつ切り出して、単語登録付きで AmiVoice に送り直す。
    1回目は配信丸ごとなので、セリフ1本ごとの感情の値が粗い。ここで細かく取り直す。
    送った結果は 配信.lines/ に残り、同じ単語登録で送った物は次から送らない。"""
    import amivoice
    import story
    clips, _, _, _, utts = select(a)
    words = story.words_of(story.load(story_json(a))[0])
    d = lines_dir(a)
    d.mkdir(exist_ok=True)

    want = {(w["written"], w["reading"]) for w in words}

    def stale(u):
        """まだ送っていないか、今の登録語のどれかを前に送った時に登録していなければ True。
        登録語は評価した候補全部から集めるので、本数を減らすと語も減る。
        前に送った時の語が今の語を全部含んでいれば、送り直さない。"""
        f = d / f"{u.idx:05d}.json"
        if not f.exists():
            return True
        sent = {(w["written"], w["reading"]) for w in json.loads(f.read_text(encoding="utf-8")).get("words", [])}
        return not want <= sent
    todo = [u for c in clips for u in c.utterances if stale(u)]
    if words:
        print("単語登録: " + ", ".join(f"{w['written']} ({w['reading']})" for w in words))
    spans = {u.idx: line_span(u, utts) for u in todo}
    total = sum(en - st for st, en in spans.values()) / 1000
    done = sum(len(c.utterances) for c in clips) - len(todo)
    print(f"切り抜き {len(clips)} 本のセリフ {done + len(todo)} 本のうち、取り直し済み {done} 本")
    print(f"これから送る: {len(todo)} 本、合計 {total:.0f} 秒 ({total / 60:.1f} 分)")
    if a.dry_run or not todo:
        return

    def one(u):
        """セリフ1本を送って保存する。同時に a.jobs 本ずつ動く。"""
        st, en = spans[u.idx]
        with tempfile.TemporaryDirectory() as td:
            audio = amivoice.cut_audio(a.media, st, en, Path(td) / "line.wav")
            try:
                res = amivoice.recognize_audio(audio, api=a.api, engine=a.engine, words=words)
            except RuntimeError as e:
                # 叫び声だけのセリフなどは「信頼度が低い」と結果ごと断られる。値なしとして残し、1回目の値を使う
                if "confidence is below the threshold" not in str(e):
                    raise
                res = {}
        segs = (res.get("sentiment_analysis") or {}).get("segments", [])
        # 切り出した音声の頭が 0 なので、配信の時刻に戻して保存する
        for s in segs:
            s["starttime"] += st
            s["endtime"] += st
        # 聞き直した書き起こし。切り出した音声の頭が 0 なので、配信の時刻に戻す。
        # 前後に食い込んだ隣のセリフの言葉は外し、このセリフの時間の中の言葉だけ使う
        toks = [(t[0], t[1] + st, t[2] + st, t[3]) for r in hl.parse_utterances(res) for t in r.tokens]
        toks = [t for t in toks if t[2] > u.start - 100 and t[1] < u.end + 100]
        text = "".join(t[0] for t in toks)
        (d / f"{u.idx:05d}.json").write_text(json.dumps(
            {"idx": u.idx, "start": st, "end": en, "text": text or u.text, "first_text": u.text,
             "tokens": toks if text else [], "words": words, "segments": segs},
            ensure_ascii=False), encoding="utf-8")
        if text and words and u.tokens:
            merged = "".join(t[0] for t in merge_words(u.tokens, toks, words))
            if merged != u.text:
                print(f"  {u.idx:05d} 単語登録で直った: {u.text} → {merged}")
        return u, len(segs)

    empty = 0
    with ThreadPoolExecutor(max_workers=a.jobs) as pool:
        for fut in as_completed([pool.submit(one, u) for u in todo]):
            u, n = fut.result()
            empty += n == 0
            print(f"  {u.idx:05d} {fmt(u.start)} 窓 {n} 個 {u.text[:20]}")
    print(f"保存: {d}  (値が空だったセリフ {empty} 本。これらは1回目の値で代わりにする)")


# ---------------------------------------------------------------------------
# 効果音と型
# ---------------------------------------------------------------------------

# 効果音の種類。se/<種類>/ に置いた音を、その感情のセリフで鳴らす
SE_KINDS = ["excite", "joy", "anger", "sad", "tense", "pop", "hook", "end"]
SE_EXT = (".wav", ".mp3", ".ogg")

# 効果音ラボで探す時の目安
SE_GUIDE = {
    "excite": ("盛り上がったセリフ", "演出「ジャジャーン」「ドーン」、大人数の声「歓声と拍手」"),
    "joy":    ("喜んだセリフ", "演出「ドンドンパフパフ」、大人数の声「歓声と拍手」"),
    "anger":  ("怒ったセリフ", "演出「ドーン」、アニメ「ショック」"),
    "sad":    ("しんみりしたセリフ", "アニメ「チーン」"),
    "tense":  ("緊張したセリフ", "アニメ「ショック」「目が点になる」"),
    "pop":    ("普段のセリフで寄った時 (縦長)", "ボタン・システム音の短い音、アニメ「ビシッとツッコミ」"),
    "hook":   ("冒頭の先出しの頭", "演出「ジャン！」"),
    "end":    ("切り抜きの終わり", "演出「ちゃんちゃん♪」"),
}


def load_se(se_dir: Path | None) -> dict:
    """種類 → [(パス, 長さ ms), ...]。se/excite/ の中の全部か、se/excite.mp3 1つ。"""
    if not se_dir:
        return {}
    out = {}
    for kind in SE_KINDS:
        files = sorted(f for f in (se_dir / kind).glob("*") if f.suffix.lower() in SE_EXT) \
            if (se_dir / kind).is_dir() else []
        files += [se_dir / (kind + e) for e in SE_EXT if (se_dir / (kind + e)).exists()]
        if files:
            out[kind] = [(f, duration_ms(f)) for f in files]
    print("効果音: " + (", ".join(f"{k} {len(v)}個" for k, v in out.items()) or "無し"))
    return out


def cmd_se_init(a):
    """効果音の置き場所 (種類ごとのフォルダ) と、何を入れるかの README を作る。"""
    d = a.dir
    for kind in SE_KINDS:
        (d / kind).mkdir(parents=True, exist_ok=True)
    rows = "\n".join(f"| `{k}/` | {SE_GUIDE[k][0]} | {SE_GUIDE[k][1]} |" for k in SE_KINDS)
    (d / "README.md").write_text(f"""# 効果音の置き場所

各フォルダに効果音 (mp3・wav・ogg) を入れる。1つのフォルダに複数入れると、順に使い回す。

| フォルダ | 鳴らす所 | 効果音ラボで探す目安 |
|---|---|---|
{rows}
""", encoding="utf-8")
    print(f"作成: {d} (フォルダ {len(SE_KINDS)} 個と README.md)")


def load_template(paths: list[Path] | None, fmt: str = "landscape", style: str | None = None) -> dict:
    """既定の template.json に、縦長なら template_short.json を、決めたスタイルを、さらに指定された型を重ねる。
    スタイルは1本の動画の中で1つだけ使う (字幕・タイトル・フォント・出方を混ぜない)。"""
    def merge(dst, src):
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v)
            else:
                dst[k] = v
        return dst
    here = Path(__file__).parent
    tpl = json.loads((here / "template.json").read_text(encoding="utf-8"))
    if fmt == "short":
        merge(tpl, json.loads((here / "template_short.json").read_text(encoding="utf-8")))
    if style and style in tpl.get("styles", {}):
        merge(tpl, tpl["styles"][style])
    for path in paths or []:
        p = path if path.exists() else here / path  # 名前だけなら同梱の型を探す
        merge(tpl, json.loads(p.read_text(encoding="utf-8")))
    return tpl


# ---------------------------------------------------------------------------
# コマンド: build (書き出し)
# ---------------------------------------------------------------------------

def cmd_build(a):
    """選んだ切り抜きを .exo と .aup2 に書き出す。概要欄の下書き・中身の一覧・得点の推移も並べて置く。
    --clip N なら N 本目だけを1本の動画として書き出す (ショートは1本ずつ)。"""
    clips, windows, scores, base, utts = select(a)
    for note in a.story_notes:
        print("話の流れで決めた範囲:", note)
    if a.clip:
        if not 1 <= a.clip <= len(clips):
            raise SystemExit(f"--clip は 1〜{len(clips)} で選ぶ")
        clips = [clips[a.clip - 1]]
    if a.order == "score":
        clips.sort(key=lambda c: -c.score)

    # スタイルを1つ決める。auto なら、選んだ切り抜きで一番多い感情から決める
    name = a.style or a.tpl.get("style", "auto")
    styles = a.tpl.get("styles", {})
    # story で LLM が場面に合う型を選んでいれば、1本だけ書き出す時はそれを使う
    if name == "auto" and len(clips) == 1 and clips[0].style in styles:
        name = clips[0].style
    if name == "auto" and styles:
        weight = {}
        for c in clips:
            weight[c.mood] = weight.get(c.mood, 0) + max(c.score, 0.1)
        top_mood = max(weight, key=weight.get) if weight else "plain"
        name = a.tpl.get("style_by_mood", {}).get(top_mood, a.tpl.get("style_default"))
    if name and name != "auto":
        if name not in styles:
            raise SystemExit(f"スタイル {name} は無い。選べるのは: " + ", ".join(styles))
        a.tpl = load_template(a.template, a.format, name)
        print(f"スタイル: {name} (" + styles[name].get("_説明", "") + ")")
    tpl = a.tpl
    if a.source_title:
        tpl["source"]["title"] = a.source_title
    if a.source_url:
        tpl["source"]["url"] = a.source_url
    # 組み立ての本体は exo.py。placed は切り抜きごとの (タイムライン上の開始フレーム, ...)
    w, h, rate, scale = probe(a.media)
    ex, placed = exo.build(clips, a.media, w, h, rate, scale, tpl, base=base,
                           effects=not a.no_effects, se_files=load_se(a.se_dir), audio=audio_only(a.media))
    out = a.out or a.media.with_suffix(".kirinuki.exo")
    ex.save(out)
    # AviUtl2 用のプロジェクトも並べて書き出す (AviUtl2 は .exo を正しく読めない所が多いため)
    import aup2
    aup2.exo_to_aup2(out, out.with_suffix(".aup2"))

    # 概要欄の下書き。元配信の明記と、切り抜きごとの元の時刻
    src = tpl["source"]
    desc = ["元配信: " + (src["title"] or "(元配信のタイトルを入れる)"),
            src["url"] or "(元配信の URL を入れる)", ""]
    fps = rate / scale
    for n, (c, (f0, _, _)) in enumerate(zip(clips, placed), 1):
        t = int((f0 - 1) / fps)
        desc.append(f"{t // 60}:{t % 60:02d} {exo.MOOD_JA.get(c.mood) or '切り抜き'} "
                    f"(元配信 {fmt(c.start)}〜)")
    cands = ex.title_cands
    if any(cands):
        desc += ["", "タイトル候補 (感情が強く、聞き違いの少ない順。言っていない言葉は足さない)"]
        for n, cs in enumerate(cands, 1):
            desc += [f"  {n}: {s}" for s in cs]
    out.with_suffix(".description.txt").write_text("\n".join(desc) + "\n", encoding="utf-8")

    # 中身を確かめるための一覧 (セリフごとの時刻・感情・取り直したか)
    csv_path = out.with_suffix(".csv")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["#", "元の開始", "元の終了", "セリフ", "感情", "強さ", "取り直し"])
        for n, c in enumerate(clips, 1):
            wr.writerow([n, fmt(c.start), fmt(c.end), f"(切り抜き 得点 {c.score:.1f})", c.mood, "", ""])
            for u in c.utterances:
                wr.writerow([n, fmt(u.start), fmt(u.end), u.text, hl.mood_of(u.emotion, base),
                             round(hl.intensity_of(u.emotion, base), 2), "済" if u.refined else ""])
    # 配信全体の得点の推移。どこが山になったかをグラフで見る時に使う
    np.savetxt(out.with_suffix(".score.tsv"),
               np.c_[[w_.start for w_ in windows], scores], fmt=["%d", "%.3f"],
               delimiter="\t", header="start_ms\tscore", comments="")

    lines = [u for c in clips for u in c.utterances]
    refined = sum(u.refined for u in lines)
    total = sum(c.end - c.start for c in clips) / 1000
    after = ex.length / fps
    print(f"尺: 切り抜いた範囲は計 {total:.0f} 秒、冒頭の先出しと間詰めを入れて {after:.0f} 秒")
    print(f"感情の窓 {len(windows)} 個、発話 {len(utts)} 個 → 切り抜き {len(clips)} 本")
    print(f"セリフ {len(lines)} 本のうち、取り直した値を使ったのは {refined} 本")
    for n, c in enumerate(clips, 1):
        moods = [hl.mood_of(u.emotion, base) for u in c.utterances]
        tally = " ".join(f"{m}{moods.count(m)}" for m in exo.MOOD_JA if moods.count(m))
        print(f"  #{n} {fmt(c.start)}-{fmt(c.end)} {c.mood:6s} 得点 {c.score:.1f}  セリフ: {tally}")
    print(f"書き出し: {out.with_suffix('.aup2')} (AviUtl2 で開く)\n一覧: {csv_path}")


# ---------------------------------------------------------------------------
# 引数
# ---------------------------------------------------------------------------

def main():
    """引数を読んで、recognize / story / refine / build / se-init のどれかを動かす。"""
    # 「ゔ」など、画面の文字コード (cp932) に無い字で止まらないようにする
    for st in (sys.stdout, sys.stderr):
        if hasattr(st, "reconfigure"):
            st.reconfigure(errors="replace")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("media", type=Path)
    common.add_argument("--json", type=Path, help="1回目の結果。既定は <動画>.amivoice.json")

    api = argparse.ArgumentParser(add_help=False)
    api.add_argument("--api", choices=["v1", "v2"], default="v1")
    api.add_argument("--engine", default="-a-general")

    pick = argparse.ArgumentParser(add_help=False)
    pick.add_argument("--top", type=int, default=10, help="切り抜きの最大本数")
    pick.add_argument("--pre", type=int, default=15, help="山の何秒前から入れるか")
    pick.add_argument("--post", type=int, default=6, help="山の何秒後まで入れるか")
    pick.add_argument("--baseline", type=int, default=90, help="緩急の基準にする前後の秒数")
    pick.add_argument("--sigma", type=float, default=2.0, help="得点が平均+何σを超えたら山とみなすか")
    pick.add_argument("--style", help="1本の動画で通すスタイル (variety / zabuton / horror / yuru / auto)。既定は型の style")
    pick.add_argument("--format", choices=["landscape", "short"], default="landscape",
                      help="short ならショート用の縦長 (1080x1920)")
    pick.add_argument("--source-url", help="元配信の URL (概要欄の下書きに入る。CC BY の素材はクレジットに必須)")
    pick.add_argument("--source-title", help="元配信のタイトル (LLM に読ませる・概要欄の下書きに入る)")
    pick.add_argument("--no-story", action="store_true", help="story.json があっても使わない")
    pick.add_argument("--template", type=Path, action="append",
                      help="型を上書きする JSON。複数渡すと順に重ねる")

    r = sub.add_parser("recognize", parents=[common, api], help="配信を丸ごと送る (1回目)")
    r.add_argument("--diarization", action="store_true", help="話者を分ける (コラボ配信向け)")
    r.set_defaults(fn=cmd_recognize)

    t = sub.add_parser("story", parents=[common, pick],
                       help="LLM に候補を評価させ、切り抜く場面・範囲・タイトルを決めさせる")
    t.add_argument("--redo", action="store_true", help="前に評価した候補も評価し直す")
    t.add_argument("--model", default="opencode-go/deepseek-v4.1-flash",
                   help="使うモデル。提供元/モデル なら OpenCode で、claude-... なら Claude API で呼ぶ")
    t.set_defaults(fn=cmd_story)

    f = sub.add_parser("refine", parents=[common, api, pick], help="セリフごとに送り直す (2回目)")
    f.add_argument("--dry-run", action="store_true", help="送らずに、使う時間だけ出す")
    f.add_argument("--jobs", type=int, default=4, help="同時に送る数")
    f.set_defaults(fn=cmd_refine)

    b = sub.add_parser("build", parents=[common, pick], help=".exo を作る")
    b.add_argument("--out", type=Path)
    b.add_argument("--order", choices=["time", "score"], default="time", help="並べる順")
    b.add_argument("--clip", type=int, help="この番号の切り抜きだけを書き出す (ショートを1本ずつ作る時)。番号は story の点の高い順")
    b.add_argument("--no-effects", action="store_true", help="拡大と振動を付けない")
    b.add_argument("--se-dir", type=Path, help="効果音の置き場所。excite.wav, joy.wav, anger.wav などを置く")
    b.set_defaults(fn=cmd_build)

    s = sub.add_parser("se-init", help="効果音の置き場所と README を作る")
    s.add_argument("dir", type=Path, nargs="?", default=Path("se"))
    s.set_defaults(fn=cmd_se_init)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
