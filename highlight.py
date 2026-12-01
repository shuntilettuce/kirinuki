"""AmiVoice の結果から、感情の緩急が大きい所を切り抜き候補として選ぶ。

考え方:
- 感情の値は配信ごと・声ごとに基準が違う。絶対値ではなく、その時刻の前後
  (既定 ±90 秒) の中央値からどれだけ跳ねたかを見る。これが「緩急」
- 跳ね方を MAD (中央値絶対偏差) で割って、値の幅が違う指標を同じ物差しにする
- 盛り上がり系の指標を重み付きで足して 1 本の得点にし、山を拾う
- 山の時刻を、書き起こしの発話の切れ目に合わせて広げる。セリフの途中で切らない

使われ方 (kirinuki.select から、この順に呼ぶ):
  parse_sentiment → 約2秒ごとの感情の窓 (Window) の並び
  parse_utterances → セリフ (Utterance) の並び。単語ごとの時刻 (tokens) も持つ
  score_windows → 窓ごとの得点 (緩急の大きさ)
  attach_emotion → セリフに、重なる窓の感情を付ける
  baseline_stats → 配信全体の普段の値。セリフの感情の種類 (mood_of) を決める時の物差し
  pick_clips → 得点の山を拾い、前後をセリフの切れ目まで広げて切り抜き候補 (Clip) にする
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import numpy as np

# 公式ドキュメントの表示名と、JSON で来うるキー名。キー名は公式に一覧が無いので、
# 候補を並べて正規化する。どれにも当たらない数値キーは名前のまま残す。
ALIASES = {
    "energy": ["energy"],
    "stress": ["stress"],
    "logical": ["emocog", "emotionalbalancedlogical", "emotionalbalanced", "logical"],
    "concentration": ["concentration"],
    "anticipation": ["anticipation"],
    "excitement": ["excitement"],
    "hesitation": ["hesitation"],
    "uncertainty": ["uncertainty"],
    "thinking": ["intensivethinking", "thinking"],
    "imagination": ["imaginationactivity", "imagination"],
    "confusion": ["embarrassment", "confusion"],
    "passion": ["passionate", "passion"],
    "brain": ["brainpower", "brainactivity"],
    "confidence": ["confidence"],
    "anger": ["aggression", "aggressionanger", "anger"],
    "atmosphere": ["atmosphere", "atmosphereconversationtrend", "calltrend"],
    "agitation": ["upset", "agitation"],
    "joy": ["content", "joy"],
    "dissatisfaction": ["dissatisfaction"],
    "extreme": ["extremeemotion", "extremefluctuation", "extreme"],
}
_LOOKUP = {a: canon for canon, al in ALIASES.items() for a in al}

# 盛り上がりの得点に使う重み。Joy と Agitation は公式に「0 を超えるのは稀」と
# あるので、0 を超えたこと自体を別に加点する。
SCORE_WEIGHTS = {"energy": 1.0, "excitement": 1.0, "passion": 0.8, "extreme": 0.8,
                 "anger": 0.5, "stress": 0.3}
RARE_BONUS = {"joy": 1.5, "agitation": 1.0, "anger": 0.8}


def _norm_key(k: str) -> str:
    """API が返す項目名 (例: "Aggression") を、このツールで使う短い名前 (例: "anger") にそろえる。"""
    return _LOOKUP.get(re.sub(r"[^a-z]", "", k.lower()), k)


# ---------------------------------------------------------------------------
# データの形
# ---------------------------------------------------------------------------

@dataclass
class Window:
    """感情の値の1区間 (約2秒)。values は {"energy": 32.0, "joy": 0.0, ...}。"""
    start: int  # ms
    end: int
    values: dict[str, float]


@dataclass
class Utterance:
    """セリフ1本 (AmiVoice が区切った発話)。時刻はすべて配信の頭からの ms。"""
    start: int
    end: int
    text: str
    speaker: str | None = None
    emotion: dict[str, float] = field(default_factory=dict)
    idx: int = -1          # 配信全体での通し番号。セリフごとの結果の保存名に使う
    refined: bool = False  # セリフ単位で取り直した値なら True
    tokens: list[tuple] = field(default_factory=list)  # (表記, 開始, 終了, 確からしさ)

    @property
    def confidence(self) -> float:
        """書き起こしの確からしさ。句読点を除いた単語の平均 (0〜1)。"""
        c = [t[3] for t in self.tokens if len(t) > 3 and t[0] not in "。、！？!?"]
        return sum(c) / len(c) if c else 1.0
    windows: list = field(default_factory=list)  # このセリフに重なる感情の窓 (取り直した物があればそれ)

    def emotion_at(self, st: int, en: int) -> dict[str, float]:
        """区切り1つ分の感情。重なる窓があればその値、無ければセリフ全体の値。"""
        ws = [w for w in self.windows if w.end > st and w.start < en]
        return average_windows(ws) if ws else self.emotion

    def chunks(self, max_chars: int, lo: int = -10**12, hi: int = 10**12,
               break_at: str = "。！？!?"):
        """字幕に出す単位に区切る。break_at の文字の後か、max_chars を超えた所で切る。
        lo〜hi の範囲に入る単語だけを使う。返り値は [(文, 開始, 終了, 単語の並び), ...]。"""
        toks = [t for t in self.tokens if t[2] > lo and t[1] < hi] or \
            ([(self.text, self.start, self.end)] if not self.tokens else [])
        out, cur = [], []
        for t in toks:
            # 句読点は字数に数えない (後ろに付くだけなので、はみ出しても読める)
            n = len("".join(x[0] for x in cur).rstrip("。、！？!?"))
            if cur and t[0] not in "。、！？!?" and n + len(t[0]) > max_chars:
                out.append(cur)
                cur = []
            cur.append(t)
            if t[0] and t[0][-1] in break_at:
                out.append(cur)
                cur = []
        if cur:
            out.append(cur)
        # 句読点だけの区切りと、1字だけの区切りは前に付ける。
        # 「よかっ」「た」のように単語が分かれていると、「た。」だけが短く出て読めないため
        merged = []
        for c in out:
            body = "".join(x[0] for x in c).rstrip("。、！？!?")
            if merged and (not body or (len(body) == 1 and merged[-1][-1][0][-1:] not in break_at)):
                merged[-1] += c
            else:
                merged.append(c)
        return [("".join(x[0] for x in c), c[0][1], c[-1][2], c) for c in merged]


@dataclass
class Clip:
    """切り抜き1本の候補。start〜end が元の配信で使う範囲、peak が山の時刻。
    score は山の得点 (感情の跳ね方)。story を通ると title などに LLM の答えが入る。"""
    start: int
    end: int
    peak: int
    score: float
    mood: str
    utterances: list[Utterance]
    title: str = ""     # LLM が付けたタイトル (story)。空ならセリフから引用する
    keyword: str = ""   # タイトルの中で目立たせる語
    concept: str = ""   # どういう動画か (1文)
    style: str = ""     # LLM が選んだ見た目の型
    comments: list = field(default_factory=list)  # 画面に出すコメント (chat.Comment)


# ---------------------------------------------------------------------------
# AmiVoice の結果を読む
# ---------------------------------------------------------------------------

def parse_sentiment(result: dict) -> list[Window]:
    """結果の sentiment_analysis を、時刻順の Window の並びにする。"""
    sa = result.get("sentiment_analysis") or {}
    if "error_code" in sa:
        raise RuntimeError(f"感情解析が失敗: {sa.get('error_code')} {sa.get('error_message')}")
    out = []
    for seg in sa.get("segments", []):
        vals = {_norm_key(k): float(v) for k, v in seg.items()
                if k not in ("starttime", "endtime") and isinstance(v, (int, float))}
        out.append(Window(int(seg["starttime"]), int(seg["endtime"]), vals))
    out.sort(key=lambda w: w.start)
    return out


def parse_utterances(result: dict) -> list[Utterance]:
    """結果の書き起こしを、時刻順の Utterance の並びにする。idx に通し番号を振る。"""
    # 結果の形は、segments が上にある形と results の下にある形がある (公式の例が揃っていない)
    segs = result.get("segments")
    if segs is None and isinstance(result.get("results"), dict):
        segs = result["results"].get("segments")
    if segs is None and isinstance(result.get("results"), list):
        segs = [{"results": [r]} for r in result["results"]]
    out = []
    for seg in segs or []:
        for r in seg.get("results", []):
            tokens = r.get("tokens", [])
            if not tokens:
                continue
            text = "".join(t.get("written", "") for t in tokens)
            st = r.get("starttime", tokens[0].get("starttime"))
            en = r.get("endtime", tokens[-1].get("endtime"))
            labels = [t.get("label") for t in tokens if t.get("label")]
            spk = max(set(labels), key=labels.count) if labels else None
            toks = [(t.get("written", ""), int(t["starttime"]), int(t["endtime"]),
                     float(t.get("confidence", 1.0)))
                    for t in tokens if "starttime" in t and "endtime" in t]
            out.append(Utterance(int(st), int(en), text, spk, tokens=toks))
    out.sort(key=lambda u: u.start)
    for i, u in enumerate(out):
        u.idx = i
    return out


# ---------------------------------------------------------------------------
# 得点 (どこが盛り上がったか)
# ---------------------------------------------------------------------------

def score_windows(windows: list[Window], baseline_ms: int = 90_000) -> np.ndarray:
    """窓ごとの盛り上がりの得点。

    指標ごとに、前後 baseline_ms の中央値からどれだけ上に跳ねたかを MAD で割って (頑健な z 値)、
    SCORE_WEIGHTS の重みで足す。0 を超えるのが稀な指標 (RARE_BONUS) は、立っただけで加点する。
    最後に隣の窓と均して、1窓だけの雑音より数秒続く山を高くする。"""
    if not windows:
        return np.zeros(0)
    # 窓ごとに「前後 baseline_ms の窓は何番から何番か」を先に求めておく
    t = np.array([(w.start + w.end) / 2 for w in windows])
    lo = np.searchsorted(t, t - baseline_ms)
    hi = np.searchsorted(t, t + baseline_ms)
    score = np.zeros(len(windows))
    for key, wgt in SCORE_WEIGHTS.items():
        x = np.array([w.values.get(key, np.nan) for w in windows])
        if np.all(np.isnan(x)):
            continue
        base = np.array([np.nanmedian(x[a:b]) for a, b in zip(lo, hi)])
        dev = x - base
        mad = np.nanmedian(np.abs(dev)) or 1.0
        # 1.4826 を掛けると、MAD が正規分布の標準偏差と同じ尺度になる
        z = np.nan_to_num(dev / (1.4826 * mad))
        score += wgt * np.clip(z, 0, 6)  # 下がった方は盛り上がりではないので数えない
    for key, wgt in RARE_BONUS.items():
        x = np.array([w.values.get(key, 0.0) for w in windows])
        score += wgt * (x > 0)
    # 2 秒窓 3 つで均す。単発の雑音より、数秒続く山を拾う
    k = np.ones(3) / 3
    return np.convolve(score, k, mode="same")


Baseline = dict[str, tuple[float, float]]  # 指標 → (中央値, MAD)。"~指標" は稀な指標の (立つ割合, 98% 点)

# 0 を超える事自体が稀な指標。ただし声の大きい人だと Anger (aggression) が普段から立つ。
# 立つ割合がこれを超えたら「0 超え」では見ない
RARE_MOODS = ("joy", "anger", "agitation")
RARE_RATE = 0.10


def baseline_stats(windows: list[Window]) -> Baseline:
    """配信全体での各指標の中央値と MAD。セリフの値をこれと比べて、その人の普段との差を見る。"""
    keys = set().union(*(w.values for w in windows)) if windows else set()
    out = {}
    for k in keys:
        x = np.array([w.values.get(k, 0.0) for w in windows])
        med = float(np.median(x))
        out[k] = (med, float(np.median(np.abs(x - med))) * 1.4826 or 1.0)
        if k in RARE_MOODS:
            out["~" + k] = (float(np.mean(x > 0)), float(np.percentile(x, 98)))
    return out


def _z(values, base, key):
    """その値が、配信の普段 (base) から何 MAD 離れているか。"""
    if key not in values:
        return 0.0
    med, mad = base.get(key, (0.0, 1.0))
    return (values[key] - med) / mad


# ---------------------------------------------------------------------------
# 感情の種類 (字幕の色・効果音・見た目の型を決めるのに使う)
# ---------------------------------------------------------------------------

def mood_of(values: dict[str, float], base: Baseline | None = None) -> str:
    """感情の種類を1つ選ぶ。base があれば配信の普段との差で、無ければ値そのもので決める。"""
    # Joy・Anger・Agitation は 0 を超える事自体が稀なので、普段との差ではなく 0 超えで見る
    if _fires(values, base, "joy"):
        return "joy"
    if _fires(values, base, "anger"):
        return "anger"
    if _fires(values, base, "agitation"):
        return "sad"
    if base:
        if _z(values, base, "dissatisfaction") >= 2.5:
            return "anger"
        if _z(values, base, "energy") + _z(values, base, "excitement") >= 3:
            return "excite"
        if max(_z(values, base, "stress"), _z(values, base, "hesitation")) >= 2:
            return "tense"
        return "plain"
    if values.get("dissatisfaction", 0) > 10:
        return "anger"
    if values.get("excitement", 0) >= 15 or values.get("energy", 0) >= 60:
        return "excite"
    if values.get("stress", 0) >= 60 or values.get("hesitation", 0) >= 15:
        return "tense"
    return "plain"


def _fires(values: dict[str, float], base: Baseline | None, key: str) -> bool:
    """稀な指標が立ったか。その配信で普段から立つなら、上位 2% に入り、しかも声の大きさだけでは説明できない時だけ。
    大声で喜んでいる所も Anger が上がるので、energy と excitement も高い時は excite に回す。"""
    v = values.get(key, 0)
    rate, top = (base or {}).get("~" + key, (0.0, 0.0))
    if rate <= RARE_RATE:
        return v > 0
    loud = _z(values, base, "energy") + _z(values, base, "excitement") >= 3
    return v >= max(top, 1e-9) and not loud


def intensity_of(values: dict[str, float], base: Baseline) -> float:
    """盛り上がりの強さ。字幕の大きさと効果音を鳴らすかの判断に使う。0 が普段。"""
    return max(0.0, sum(w * max(0.0, _z(values, base, k)) for k, w in SCORE_WEIGHTS.items())
               / sum(SCORE_WEIGHTS.values()))


def average_windows(windows: list[Window]) -> dict[str, float]:
    """いくつかの窓をまとめて1つの感情の値にする。セリフ1本分の感情を出すのに使う。"""
    keys = set().union(*(w.values for w in windows)) if windows else set()
    # 稀にしか立たない指標は平均すると薄まるので最大値を使う
    rare = set(RARE_BONUS)
    return {k: float((np.max if k in rare else np.mean)([w.values.get(k, 0.0) for w in windows]))
            for k in keys}


def attach_emotion(utts: list[Utterance], windows: list[Window]) -> None:
    """各発話に、時間が重なる感情窓の平均を付ける。"""
    if not windows:
        return
    starts = np.array([w.start for w in windows])
    ends = np.array([w.end for w in windows])
    for u in utts:
        idx = np.where((starts < u.end) & (ends > u.start))[0]
        if len(idx) == 0:
            continue
        u.windows = [windows[i] for i in idx]
        u.emotion = average_windows(u.windows)


# ---------------------------------------------------------------------------
# 切り抜き候補を拾う
# ---------------------------------------------------------------------------

def pick_clips(utts: list[Utterance], windows: list[Window], scores: np.ndarray,
               top: int = 10, min_gap_ms: int = 60_000, pre_ms: int = 15_000,
               post_ms: int = 6_000, max_len_ms: int = 90_000,
               threshold_sigma: float = 2.0, base: Baseline | None = None) -> list[Clip]:
    """得点の高い順に山を top 個まで拾い、山の pre_ms 前〜post_ms 後に重なるセリフで候補を作る。

    - 得点が「平均 + threshold_sigma × 標準偏差」に届かない所は山とみなさない
    - 山どうしは min_gap_ms (60秒) 以上離す。同じ場面から何本も拾わないため
    - 範囲はセリフの切れ目まで広げるので、セリフの途中では切れない
    - 範囲が重なった候補は1本につなぐ
    返り値は時刻順。"""
    if len(scores) == 0:
        return []
    # 1. 山を拾う (得点の高い順に見て、近すぎる物は飛ばす)
    thr = scores.mean() + threshold_sigma * scores.std()
    order = np.argsort(-scores)
    peaks: list[int] = []
    for i in order:
        if scores[i] < thr or len(peaks) >= top:
            break
        c = (windows[i].start + windows[i].end) // 2
        if all(abs(c - p) >= min_gap_ms for p in peaks):
            peaks.append(c)

    # 2. 山ごとに、前後に重なるセリフを集めて範囲を決める
    clips = []
    for p in peaks:
        lo, hi = p - pre_ms, p + post_ms
        inside = [u for u in utts if u.end > lo and u.start < hi]
        if not inside:
            continue
        st, en = inside[0].start, inside[-1].end
        if en - st > max_len_ms:  # 長すぎる時は山の側を残す
            st = max(st, p - max_len_ms * 2 // 3)
            en = min(en, st + max_len_ms)
            inside = [u for u in inside if u.end > st and u.start < en]
        st = max(0, st - 300)  # 息継ぎの頭を少し残す
        en = en + 500
        wi = int(np.argmin([abs((w.start + w.end) // 2 - p) for w in windows]))
        clips.append(Clip(st, en, p, float(scores[wi]), mood_of(windows[wi].values, base), inside))

    # 3. 重なった候補はつなぐ。山は得点の高い方を残す
    clips.sort(key=lambda c: c.start)
    merged: list[Clip] = []
    for c in clips:
        if merged and c.start <= merged[-1].end:
            m = merged[-1]
            m.end = max(m.end, c.end)
            ids = {id(u) for u in m.utterances}
            m.utterances += [u for u in c.utterances if id(u) not in ids]
            if c.score > m.score:
                m.peak, m.score, m.mood = c.peak, c.score, c.mood
        else:
            merged.append(c)
    return merged
