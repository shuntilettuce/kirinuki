"""AviUtl 拡張編集のオブジェクトファイル (.exo) を、切り抜きの型 (template.json) に沿って書き出す。

.exo は INI に似た書式で、Shift-JIS で保存する。テキストの中身だけは
UTF-16LE を16進にして 4096 桁まで 0 で埋める決まり。

レイヤーの割り当て (LAYER):
  1: 背景 (縦長の時だけ。一色の面か、同じ動画を画面いっぱいに広げてぼかした物)
  3: 動画 (元の配信から切り出した物。間を詰めた所で分かれる)
  4: 音声 (動画と連携)
  5: 演出 (拡大・振動のフィルタオブジェクト。下の 1〜4 にだけかかり、字幕は揺らさない)
  6: 光 (強く出た区切りの頭で、画面を数コマ白くする)
  7: 飾り (タイトルの下の色の帯、出典)
  8: 帯 (感情が出た字幕の下に敷く色の帯、普段の字幕の座布団)
  9: 字幕 (区切りごと。見た目と出方は型から選ぶ。大事な語は色と大きさを変える)
  11: セリフの効果音
  12: タイトル (山のセリフから作る下書き。切り抜きごとに書き換える前提)
  13: 区切りの効果音 (先出しの頭と、切り抜きの終わり)
  15〜16: コメントの札 (面と文字)
  17〜22: 音量の注意 (叫び声で音が割れそうな所に、確かめるための目印を出す)

字幕・演出・効果音は、セリフ単位で取り直した感情 (refine) があればそれで決める。

このファイルの中の分け方:
  ExoWriter         .exo の書式だけを知っている。動画・音声・テキスト・図形を1つずつ置く
  jetcut_spans など  無言を詰める (どこを残すか)。gain_steps は叫び声だけ音量を下げる
  wrap / fit_size   字幕を画面の幅に折る
  Builder           型 (template.json) を読んで、切り抜き1本を組み立てる。入口は Builder.clip
  build             kirinuki.cmd_build から呼ぶ入口。切り抜きごとに Builder.clip を呼ぶ

Builder.clip の流れ:
  1. 先出し: 一番強いセリフを冒頭に数秒だけ先に見せる (hook)
  2. jetcut_spans で残す範囲を決め、place で動画と音声を並べる
  3. lines で字幕・演出・効果音を置く (セリフごとの感情で見た目を変える)
  4. comment_cards でコメントの札、volume_warning で音量の目印
  5. 出典 (クレジット) とタイトルを置く
効果音は se/ の種類ごとのフォルダに置く (python kirinuki.py se-init で置き場所を作る)。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
import re
from pathlib import Path

import fontsize

from highlight import Clip, Utterance, intensity_of, mood_of

MOOD_JA = {"excite": "盛り上がり", "joy": "喜び", "anger": "怒り", "sad": "しんみり",
           "tense": "緊張", "plain": ""}
LAYER = {"bg": 1, "video": 3, "audio": 4, "fx": 5, "flash": 6, "deco": 7, "band": 8,
         "sub": 9, "se": 11, "title": 12, "se2": 13,
         # 同じレイヤーに同じ時刻の物は2つ置けないので、札の面と文字は分ける
         "card_bg": 15, "card": 16, "warn_edge": 17, "warn_bg": 18, "warn_icon": 19, "warn_mark": 20,
         "warn": 21, "warn_sub": 22}
PUNCT = "。、！？!?"
# 普段の字幕の見た目。(話者の色, 設定の縁の色) → (文字の色, 縁の色)
LOOKS = {
    "fill": lambda th, e: (th, e),                    # 話者の色の文字に、設定の縁
    "fill_white": lambda th, e: (th, "ffffff"),       # 話者の色の文字に白い縁
    "edge": lambda th, e: ("ffffff", th),             # 白文字に話者の色の縁
    "dark_band": lambda th, e: ("ffffff", "000000"),  # 白文字に黒い縁、下に黒い座布団
    "yellow": lambda th, e: ("ffe100", "000000"),     # 黄色い文字に黒い縁 (バラエティ風)
    "white": lambda th, e: ("ffffff", "000000"),      # 白文字に黒い縁 (座布団なし)
    "ink": lambda th, e: ("1a1a1a", "ffffff"),        # 黒い文字に白い縁 (白い面の上で読みやすい)
}
PARTICLES = set("はがをにでとものへやてねよなかだ") | {"です", "ます", "した", "って", "けど", "から", "まで"}


ENDINGS = {"ました", "でした", "います", "いました", "ません", "ない", "られ", "れる", "ている",
           "ちゃう", "だった", "ですね", "ますね"}


def _kanji_kata(ch: str) -> bool:
    """漢字・カタカナ・数字か。タイトルで目立たせる語を探す時に使う。"""
    return "一" <= ch <= "鿿" or "゠" <= ch <= "ヿ" or ch.isdigit()


def keyword_of(toks, allow_kana: bool = False) -> str | None:
    """区切りの中で一番目立たせる語。漢字かカタカナだけの語 (名詞が多い) を優先し、長い方を選ぶ。
    「っ」で終わる動詞の途中や、語尾・助詞は選ばない。allow_kana なら、ひらがなだけの3字以上の語も候補。"""
    cands = []
    for t in toks:
        w = t[0]
        if not w or len(w) < 2 or w in PUNCT or w in PARTICLES or w in ENDINGS or w.endswith("っ"):
            continue
        has = any(_kanji_kata(ch) for ch in w)
        if not has and not (allow_kana and len(w) >= 3):
            continue
        cands.append((all(_kanji_kata(ch) for ch in w), has, len(w), w))
    return max(cands)[3] if cands else None


def _hex_text(s: str) -> str:
    """テキストを exo の書き方 (UTF-16LE の16進、4096 桁まで 0 で埋める) にする。"""
    h = s.replace("\n", "\r\n").encode("utf-16-le").hex()
    return h[:4096].ljust(4096, "0")


def _mv(v, nd: int) -> str:
    """値1つなら固定、(始め, 終わり) なら直線移動。exo では「始め,終わり,1」と書く。"""
    if isinstance(v, tuple):
        a, b = v
        if round(a, nd) == round(b, nd):
            return f"{a:.{nd}f}"
        return f"{a:.{nd}f},{b:.{nd}f},1"
    return f"{v:.{nd}f}"


def _draw(x=0.0, y=0.0, scale=100.0, rot=0.0, alpha=0.0, ease=None) -> str:
    """ease は {"拡大率": "戻る", ...}。動く項目の動き方を、aviutl2/@kirinuki.tra2 の名前で持つ。
    exo には書けないので _ease の行に残し、aup2.py が読む。"""
    s = (f"_name=標準描画\nX={_mv(x, 1)}\nY={_mv(y, 1)}\nZ=0.0\n拡大率={_mv(scale, 2)}\n"
         f"透明度={_mv(alpha, 1)}\n回転={rot:.2f}\nblend=0\n")
    if ease:
        s += "_ease=" + ",".join(f"{k}:{v}" for k, v in ease.items()) + "\n"
    return s


# ---------------------------------------------------------------------------
# .exo の書式
# ---------------------------------------------------------------------------

class ExoWriter:
    """.exo を組み立てる。置いた物は objs に溜め、save で1つのファイルにする。
    フレームは 1 から数える。length はタイムライン全体の長さ (一番後ろの物の終わり)。"""

    def __init__(self, width: int, height: int, rate: int, scale: int):
        self.w, self.h, self.rate, self.scale = width, height, rate, scale
        self.objs: list[str] = []
        self.length = 1
        self.title_cands: list[list[str]] = []  # 切り抜きごとのタイトルの候補。概要欄に書く

    def frames(self, ms: float) -> int:
        return int(round(ms / 1000 * self.rate / self.scale))

    def _obj(self, start: int, end: int, layer: int, parts: list[str], extra: str = "") -> None:
        """オブジェクト1つを置く。parts は効果を上から順に並べた物 (素材 → フィルタ → 描画)。"""
        i = len(self.objs)
        head = f"[{i}]\nstart={start}\nend={end}\nlayer={layer}\n{extra}overlay=1\n"
        body = "".join(f"[{i}.{j}]\n{p}" for j, p in enumerate(parts))
        self.objs.append(head + body)
        self.length = max(self.length, end)

    def video(self, start, end, file, src_frame, group, layer, scale=100.0, y=0.0, blur=0,
              speed=1.0):
        parts = [f"_name=動画ファイル\n再生位置={src_frame + 1}\n再生速度={speed * 100:.1f}\n"
                 f"ループ再生=0\nアルファチャンネルを読み込む=0\nfile={file}\n"]
        if blur:
            parts.append(f"_name=ぼかし\n範囲={blur}\n縦横比=0.0\n光の強さ=0\nサイズ固定=1\n")
        parts.append(_draw(y=y, scale=scale))
        self._obj(start, end, layer, parts, extra=f"group={group}\n")

    def audio(self, start, end, file, src_sec, group, layer, linked=True, volume=100.0, speed=1.0):
        """元の配信の音を src_sec 秒の所から置く。効果音もこれで置く (linked=False)。"""
        self._obj(start, end, layer, [
            f"_name=音声ファイル\n再生位置={src_sec:.2f}\n再生速度={speed * 100:.1f}\nループ再生=0\n"
            f"動画ファイルと連携={1 if linked else 0}\nfile={file}\n",
            f"_name=標準再生\n音量={volume:.1f}\n左右=0.0\n",
        ], extra=(f"group={group}\n" if group else "") + "audio=1\n")

    def text(self, start, end, layer, s, size, color, edge, y, align=7, font="メイリオ", x=0.0,
             outer=None, outer_size=0, scale=100.0, rot=0.0, shake=0, outers=(), cps=0.0,
             alpha=0.0, ease=None):
        """outer を渡すと縁取りフィルタでもう一重の縁を付ける (二重縁取り)。outers で更に重ねる。
        shake は文字を震わせる強さ。cps は1秒に何文字ずつ出すか (表示速度)。"""
        # 型のサイズは、源泉丸ゴシックの行の高さで決めてある。AviUtl2 のサイズは字の大きさ (em) なので、
        # 源泉丸ゴシックの 行の高さ/字の大きさ で割って書く。フォントによらず字の大きさが揃う
        k = 1 / fontsize.REF
        size = int(round(size * k))
        s = re.sub(r"<s(\d+)>", lambda m: f"<s{int(round(int(m.group(1)) * k))}>", s)
        # 縁は「縁取り文字」に任せず、縁取りフィルタで太さを決める。AviUtl2 の縁取り文字は細く、
        # 太さも変えられないため。字の大きさの 8% を縁にする
        extra = [f"_name=縁取り\nサイズ={max(2, round(size * 0.08))}\nぼかし=0\ncolor={edge}\nfile=\n"]
        for oc, osz in [(outer, outer_size), *outers]:
            if oc and osz:
                extra.append(f"_name=縁取り\nサイズ={osz}\nぼかし=0\ncolor={oc}\nfile=\n")
        if shake:
            extra.append(f"_name=振動\nX={shake}\nY={shake}\nZ=0\n周期=1\nランダムに強さを変える=1\n"
                         f"複雑に振動=0\n")
        self._obj(start, end, layer, [
            f"_name=テキスト\nサイズ={size}\n表示速度={cps:.1f}\n文字毎に個別オブジェクト=0\n"
            f"移動座標上に表示する=0\n自動スクロール=0\nB={0 if fontsize.heavy(font) else 1}\nI=0\n"
            f"type=0\nautoadjust=0\n"
            f"soft=1\nmonospace=0\nalign={align}\nspacing_x=0\nspacing_y=0\nprecision=1\n"
            f"color={color}\ncolor2={edge}\nfont={font}\ntext={_hex_text(s)}\n",
            *extra,
            _draw(x=x, y=y, scale=scale, rot=rot, alpha=alpha, ease=ease),
        ])

    def shape(self, start, end, layer, kind, color, size=100, aspect=0.0, y=0.0, alpha=0.0,
              scale=100.0, ease=None, x=0.0):
        """図形。kind は aup2.FIGURE の番号 (0=背景、2=四角形、3=三角形)。aspect は縦横比 (負なら横長)。alpha は透明度 %。
        scale・alpha・y に (始め, 終わり) を渡すと、ease の動き方で動く。"""
        self._obj(start, end, layer, [
            f"_name=図形\nサイズ={size}\n縦横比={aspect:.1f}\nライン幅=4000\ntype={kind}\n"
            f"color={color}\nname=\n",
            _draw(x=x, y=y, scale=scale, alpha=alpha, ease=ease),
        ])

    def zoom(self, start, end, layer, rate=112.0):
        """下のレイヤーを拡大するフィルタ。強いセリフで画面に寄る演出。"""
        self._obj(start, end, layer, [f"_name=拡大率\n拡大率={rate:.2f}\nX=100.00\nY=100.00\n"])

    def shake(self, start, end, layer, power=8):
        """下のレイヤーを揺らすフィルタ。"""
        self._obj(start, end, layer, [
            f"_name=振動\nX={power}\nY={power}\nZ=0\n周期=1\nランダムに強さを変える=1\n複雑に振動=0\n"])

    def save(self, path: Path):
        """Shift-JIS・CRLF で書く (.exo の決まり)。"""
        head = (f"[exedit]\nwidth={self.w}\nheight={self.h}\nrate={self.rate}\nscale={self.scale}\n"
                f"length={self.length}\naudio_rate=48000\naudio_ch=2\n")
        data = (head + "".join(self.objs)).replace("\n", "\r\n")
        try:
            path.write_bytes(data.encode("cp932"))
        except UnicodeEncodeError as e:
            raise SystemExit(
                f".exo は Shift-JIS で保存する決まりで、使えない文字が入っている: {e.object[e.start:e.end]!r}\n"
                "動画のパスやセリフに Shift-JIS に無い文字がある。ファイル名か置き場所を変えてください") from e


# ---------------------------------------------------------------------------
# 無言を詰める・音量
# ---------------------------------------------------------------------------

@dataclass
class Span:
    """元の配信のこの範囲を、タイムラインのこの位置に置く。"""
    src_start: int
    src_end: int
    tl_start: int = 0  # フレーム


LOUD_STEP_MS = 100  # 音の大きさを測る刻み


def loudness(media: str, lo: int, hi: int) -> list[float]:
    """lo〜hi (ms) の音の大きさ (dBFS) を LOUD_STEP_MS ごとに。測れなければ空。"""
    import subprocess

    import numpy as np
    sr = 8000
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{lo / 1000:.3f}",
                        "-to", f"{hi / 1000:.3f}", "-i", media, "-vn", "-ac", "1", "-ar", str(sr),
                        "-f", "s16le", "-"], capture_output=True)
    x = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768
    n = sr * LOUD_STEP_MS // 1000
    k = len(x) // n
    if k == 0:
        return []
    rms = np.sqrt(np.mean(x[:k * n].reshape(k, n) ** 2, axis=1) + 1e-12)
    return list(20 * np.log10(rms))


def gain_steps(db: list[float], cap_db: float, floor_db: float = -45.0, step_db: float = 2.0,
               min_ms: int = 300, min_cut_db: float = 4.0) -> list[tuple[int, float]]:
    """普段の声 (鳴っている所の真ん中の大きさ) より cap_db 以上大きい所を下げる量。
    返り値は [(始まりの刻みの番号, 下げる dB (0 以下))] で、変わり目だけ。
    急に下がって聞こえないよう、大きい所の 0.3 秒前から下げ始め、0.5 秒後まで下げたままにする。"""
    import numpy as np
    if not db:
        return [(0, 0.0)]
    a = np.array(db)
    on = a[a > floor_db]
    if len(on) < 5:
        return [(0, 0.0)]
    ref = float(np.median(on))
    over = np.maximum(a - (ref + cap_db), 0)
    pre, post = 300 // LOUD_STEP_MS, 500 // LOUD_STEP_MS
    held = np.array([over[max(0, i - post):i + pre + 1].max() for i in range(len(over))])
    g = -np.round(held / step_db) * step_db
    g[g > -min_cut_db] = 0.0  # 少しだけ大きい所は触らない (区切りが増えるだけで、聞いても分からない)
    # 短すぎる区切りは前に寄せる (音量の変わり目が細かく続くとぶつぶつ聞こえる)
    runs, i = [], 0
    while i < len(g):
        j = i
        while j < len(g) and g[j] == g[i]:
            j += 1
        if runs and (j - i) * LOUD_STEP_MS < min_ms:
            runs[-1][2] = j
        else:
            runs.append([i, float(g[i]), j])
        i = j
    out = []
    for s, v, _ in runs:
        if not out or out[-1][1] != v:
            out.append((s, v))
    return out


def sound_spans(media: str, lo: int, hi: int, db: float, min_ms: int = 300) -> list[tuple[int, int]]:
    """lo〜hi の中で音が鳴っている所 (ms)。ffmpeg の silencedetect で無音の所を探し、その残り。
    叫び声やゲームの効果音は文字にならないので、言葉の時刻だけで詰めると消えてしまう。"""
    import subprocess
    r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", f"{lo / 1000:.3f}", "-to", f"{hi / 1000:.3f}",
                        "-i", media, "-vn", "-af", f"silencedetect=noise={db}dB:d={min_ms / 1000}",
                        "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    quiet, st = [], None
    for m in re.finditer(r"silence_(start|end): ([\d.]+)", r.stderr):
        t = lo + int(float(m.group(2)) * 1000)
        if m.group(1) == "start":
            st = t
        elif st is not None:
            quiet.append((st, t))
            st = None
    if st is not None:
        quiet.append((st, hi))
    out, cur = [], lo
    for a, b in quiet:
        if a - cur >= 80:
            out.append((cur, a))
        cur = max(cur, b)
    if hi - cur >= 80:
        out.append((cur, hi))
    return out


def jetcut_spans(utts: list[Utterance], tpl: dict, lo: int, hi: int, media: str | None = None) -> list[Span]:
    """残す範囲を決める。word_level なら単語の時刻で、句読点が持つ間 (息継ぎ) も詰める。
    keep_sound_db があれば、言葉の無い所でも音が鳴っている所 (叫び声・ゲームの音) は残す。"""
    jc = tpl["jetcut"]
    utts = sorted(utts, key=lambda u: u.start)
    if not jc["enabled"] or not utts:
        return [Span(lo, hi)]
    iv = []
    if jc.get("word_level"):
        iv = [(t[1], t[2]) for u in utts for t in u.tokens
              if t[0] and t[0] not in PUNCT and t[2] > lo and t[1] < hi]
    if not iv:
        iv = [(max(u.start, lo), min(u.end, hi)) for u in utts]
    if media and jc.get("keep_sound_db") is not None:
        # 最初の言葉より前・最後の言葉より後の音は足さない (切り抜きの頭と終わりは言葉で決める)
        first, last = iv[0][0], max(e for _, e in iv)
        # 言葉の無い音は、1か所につき頭の keep_sound_max_ms まで。ゲームの環境音が鳴り続ける所を
        # 丸ごと残すと、無言で歩く所が残って長くなる
        cap = jc.get("keep_sound_max_ms", 1500)
        iv += [(max(a, first), min(b, last, max(a, first) + cap))
               for a, b in sound_spans(media, lo, hi, jc["keep_sound_db"]) if b > first and a < last]
        # 周りより大きく跳ねる音 (叫び声・物音) は、長い音の途中にあっても残す
        prof = loudness(media, first, last)
        if prof:
            import numpy as np
            ref = float(np.median(prof))
            burst = jc.get("burst_db", 10.0)
            for i, v in enumerate(prof):
                if v > ref + burst:
                    t = first + i * LOUD_STEP_MS
                    iv.append((t, t + LOUD_STEP_MS))
        iv.sort()
    half = jc["keep_ms"] // 2
    spans = [Span(max(lo, iv[0][0] - half), iv[0][1] + half)]
    reach = iv[0][1]  # ここまでに残すと決めた所の終わり。長い音の区間の中に言葉があっても二重に置かない
    for s, e in iv[1:]:
        if s - reach <= jc["max_gap_ms"]:
            spans[-1].src_end = max(spans[-1].src_end, e + half)  # 自然な間は残す
        else:
            spans.append(Span(max(s - half, spans[-1].src_end), e + half))
        reach = max(reach, e)
    spans[-1].src_end = min(spans[-1].src_end, hi)
    return spans


# ---------------------------------------------------------------------------
# 字幕の文字
# ---------------------------------------------------------------------------

def unsure(u: Utterance) -> bool:
    """聞き違いらしい短いセリフ。叫び声が「連合」のような別の語になる事がある。
    言っていない言葉を大きく出さないよう、字幕と先出しには使わない (音と映像は残す)。"""
    return len(u.text.rstrip(PUNCT)) <= 3 and u.confidence < 0.75


def wrap(s: str, size: int, width: int) -> str:
    """画面の幅に入らない時は2行に折る。句読点は幅に数えない。折る所は真ん中に近い助詞の後ろ。"""
    body = s.rstrip(PUNCT)
    if len(body) * size <= width * 0.92 or len(body) < 4:
        return s
    # 折ってよい所: 助詞の後ろと、字の種類が変わる所 (ひらがな→漢字・カタカナ、カタカナ⇔漢字)。
    # 「フォロビン/ゴ達成です」のように語の途中で折らない。長い方の行が一番短くなる所を選ぶ
    def kind(ch):
        """字の種類 (ひらがな・カタカナ・漢字・そのほか)。"""
        if "ぁ" <= ch <= "ゟ":
            return "h"
        if "゠" <= ch <= "ヿ":
            return "k"
        if "一" <= ch <= "鿿" or ch in "々〆":
            return "c"
        return "o"
    # 「お知らせ」「ご報告」の お・ご の後ろでは折らず、前で折る。助詞の後ろは少し優先する
    cands = {}
    for i in range(1, len(body)):
        p, ch = body[i - 1], body[i]
        a, b = kind(p), kind(ch)
        if p in "はがをにでとものへやて、" and not (p in "おご" and b == "c"):
            cands[i] = 0.0
        elif p in "おご" and b == "c":
            continue
        elif ch in "おご" and i + 1 < len(body) and kind(body[i + 1]) == "c":
            cands[i] = 1.0
        elif (a, b) in {("h", "c"), ("h", "k"), ("k", "c"), ("c", "k")}:
            cands[i] = 1.0
    ok = [i for i in cands if min(i, len(body) - i) >= max(2, len(body) // 4)]
    m = (min(ok, key=lambda i: max(i, len(body) - i) + cands[i] * 0.8) if ok
         else (len(body) + 1) // 2)
    return s[:m] + "\n" + s[m:]


def fit_size(text: str, size: int, width: int, margin: float = 0.9) -> int:
    """折った後も一番長い行が画面の幅に入らない時は、入る大きさまで字を小さくする。"""
    longest = max(len(line.rstrip(PUNCT)) for line in text.split("\n"))
    return min(size, int(width * margin / max(longest, 1)))


# ---------------------------------------------------------------------------
# 切り抜き1本を組み立てる
# ---------------------------------------------------------------------------

class Builder:
    """型 (tpl) に沿って、切り抜きをタイムラインに置いていく。cursor は次に置くフレーム。

    見た目の選び方 (once) は、1本の動画の中では変えない。字幕の出方などが途中で変わると落ち着かないため。"""

    def __init__(self, ex: ExoWriter, file: str, src_wh: tuple[int, int], tpl: dict, base,
                 se_files: dict, effects: bool, audio_file: str | None = None):
        self.ex, self.file, self.tpl, self.base = ex, file, tpl, base
        # 元の配信の音は、動画とは別のファイル (音だけを抜き出した物) から読む。
        # AviUtl2 で動画ファイルと音声ファイルが同じファイルを読むと、2つ目の音声オブジェクトから
        # 音が出なくなる
        self.audio_file = audio_file or file
        self.se_files, self.effects = se_files or {}, effects
        self.cursor = 1  # 拡張編集のフレームは 1 から数える
        self.group = 0
        self.last_se = -10**9
        self.tempo_i = 0
        self.tilt_i = 0
        self.loud_parts: list[tuple[int, int]] = []  # 音を大きく下げた所 (タイムラインのフレーム)
        self.speakers: dict[str | None, int] = {}
        self.se_turn: dict[str, int] = {}
        self.layer_end: dict[int, int] = {}
        sw, sh = src_wh
        lay = tpl["layout"]
        # 動画を画面に収める拡大率。video_scale > 1 なら左右がはみ出し、画面の端で切れる
        self.fit = min(ex.w / sw, ex.h / sh) * 100 * lay.get("video_scale", 1.0)
        self.cover = max(ex.w / sw, ex.h / sh) * 100   # 背景を画面いっぱいにする拡大率
        self.video_y = ex.h * lay["video_y_ratio"]
        self.bg = lay["background"] == "blur"
        self.panel = lay.get("panel_color") if lay["background"] == "panel" else None
        vh = sh * self.fit / 100
        # 画面の上端から測った、動画の上端と下端
        self.video_top = ex.h / 2 + self.video_y - vh / 2
        self.video_bottom = ex.h / 2 + self.video_y + vh / 2
        self.speed = float(tpl.get("speed", 1.0))
        self.rng = random.Random(tpl["variants"].get("seed", 7))
        self.last_strong_f: int | None = None  # 前に大きい字幕を出したフレーム
        # 見た目と出方は動画1本で1つに決めて通す。候補が並んでいれば最初に1つだけ選ぶ
        v = tpl["variants"]
        once = lambda key, dflt: (self.rng.choice(v[key]) if isinstance(v.get(key), list)
                                  else v.get(key, dflt))
        self.look = once("plain_looks", "scheme")
        self.entrance = once("plain_entrances", "none")
        self.strong_entrance = once("strong_entrances", "none")
        self.strong_band = bool(once("strong_band", False))

    def place(self, spans: list[Span]) -> tuple[int, int]:
        """範囲を順に並べ、動画と音声を置く。並べた全体の最初と最後のフレームを返す。"""
        first = self.cursor
        # 叫び声などで急に大きくなる所は、音声を区切ってそこだけ音量を下げる
        ld = self.tpl.get("loudness", {})
        gains = []
        if ld.get("enabled") and spans:
            lo = min(sp.src_start for sp in spans)
            prof = loudness(self.file, lo, max(sp.src_end for sp in spans))
            # 普段の声の大きさは、使う所だけから測る (詰めて捨てる所は数えない)
            used = [v for i, v in enumerate(prof)
                    if any(sp.src_start <= lo + i * LOUD_STEP_MS < sp.src_end for sp in spans)]
            steps = gain_steps(used, ld.get("cap_db", 6.0))
            # used の番号を元の時刻 (ms) に戻す
            times = [lo + i * LOUD_STEP_MS for i, _ in enumerate(prof)
                     if any(sp.src_start <= lo + i * LOUD_STEP_MS < sp.src_end for sp in spans)]
            gains = [(times[i], g) for i, g in steps if i < len(times)]
        for sp in spans:
            n = self.ex.frames((sp.src_end - sp.src_start) / self.speed)
            if n <= 0:
                continue
            self.group += 1
            sp.tl_start = self.cursor
            e = self.cursor + n - 1
            src = self.ex.frames(sp.src_start)
            if self.bg:
                self.ex.video(self.cursor, e, self.file, src, self.group, LAYER["bg"],
                              scale=self.cover, blur=40, speed=self.speed)
            self.ex.video(self.cursor, e, self.file, src, self.group, LAYER["video"],
                          scale=self.fit, y=self.video_y, speed=self.speed)
            self.place_audio(sp, self.cursor, e, gains)
            self.cursor = e + 1
        return first, self.cursor - 1

    def place_audio(self, sp: Span, start: int, end: int, gains: list[tuple[int, float]]):
        """1つの範囲の音を置く。gains [(元の時刻 ms, dB)] の変わり目で区切り、それぞれの音量にする。
        区切った音は動画とつながないので、動画を動かしても音はずれる (人が直す時は音もまとめて動かす)。"""
        g0 = 0.0
        cuts = []
        for t, g in gains:
            if t <= sp.src_start:
                g0 = g
            elif t < sp.src_end:
                cuts.append((t, g))
        if not cuts and g0 == 0.0:
            self.ex.audio(start, end, self.audio_file, sp.src_start / 1000, self.group,
                          LAYER["audio"], speed=self.speed)
            return
        pieces = [(sp.src_start, g0)] + cuts
        for k, (t, g) in enumerate(pieces):
            s = start + self.ex.frames((t - sp.src_start) / self.speed)
            e = (start + self.ex.frames((pieces[k + 1][0] - sp.src_start) / self.speed) - 1
                 if k + 1 < len(pieces) else end)
            if e < s:
                continue
            if g <= -self.tpl.get("loudness", {}).get("warn_db", 6.0):
                self.loud_parts.append((s, e))  # 音量注意を出す所
            self.ex.audio(s, e, self.audio_file, t / 1000, None, LAYER["audio"],
                          linked=False, volume=100.0 * 10 ** (g / 20), speed=self.speed)

    def volume_warning(self, first: int, last: int):
        """叫び声などで音が急に跳ねる所 (音量を warn_db 以上下げた所) があれば、
        動画の頭から一番最後のその所が終わるまで、動画の左下に「音量注意」の札を出す。"""
        ld = self.tpl.get("loudness", {})
        if not self.loud_parts or not ld.get("warning", True):
            return
        # 見た目: 黒い縁の黄色い札に、黒い警告の三角 (中に「！」) と極太の「音量注意」。札の上に小さく一言。
        # 左から滑り込んで出て、大きい音の1秒前からは黄色と赤で点滅して知らせる
        ex = self.ex
        end = min(last, max(e for _, e in self.loud_parts) + ex.frames(500))
        loud_at = min(s for s, _ in self.loud_parts)
        s = int(ex.w * ld.get("warning_size_w", 0.05))
        label = ld.get("warning_text", "音量注意")
        sub = ld.get("warning_sub", "この先 大きな音が出ます")
        font = ld.get("warning_font", "Dela Gothic One")
        pad, gap, icon = s * 0.5, s * 0.35, s * 1.3
        ls = s * 1.15  # 「音量注意」の字の大きさ
        text_w = len(label) * ls * 0.95
        w, h = pad + icon + gap + text_w + pad, s * 1.75
        b = max(4.0, s * 0.12)  # 黒い縁の太さ
        x0 = -ex.w / 2 + ex.w * 0.03 + w / 2 + b
        y0 = self.video_bottom - ex.h / 2 - h / 2 - b - ex.h * 0.012
        x_icon = x0 - w / 2 + pad + icon / 2
        x_text = x_icon + icon / 2 + gap + text_w / 2
        calm = (ld.get("warning_bg", "ffd400"), "111111", ld.get("warning_bg", "ffd400"), "111111")
        alarm = ("e60012", "ffffff", "e60012", "ffffff")  # (札, 三角, 「！」, 文字)

        def put(a: int, bb: int, pal, **mv):
            """札一式を a〜bb フレームに置く。mv は動き (x を (始め, 終わり) で渡すと、全部同じだけずらす)"""
            if bb < a:
                return
            dx = mv.pop("dx", None)
            xs = (lambda x: (x + dx, x)) if dx is not None else (lambda x: x)
            edge = dict(size=w + 2 * b, aspect=-(1 - (h + 2 * b) / (w + 2 * b)) * 100)
            ex.shape(a, bb, LAYER["warn_edge"], 2, "000000", **edge, y=y0, x=xs(x0), **mv)
            ex.shape(a, bb, LAYER["warn_bg"], 2, pal[0], size=w, aspect=-(1 - h / w) * 100,
                     y=y0, x=xs(x0), **mv)
            ex.shape(a, bb, LAYER["warn_icon"], 3, pal[1], size=icon, y=y0, x=xs(x_icon), **mv)
            ex.text(a, bb, LAYER["warn_mark"], "!", int(s * 0.8), pal[2], pal[1], y=y0 + icon * 0.12,
                    align=4, font=font, x=xs(x_icon), **mv)
            ex.text(a, bb, LAYER["warn"], label, int(ls), pal[3], pal[0], y=y0, align=4, font=font,
                    x=xs(x_text), **mv)
            if sub:
                ex.text(a, bb, LAYER["warn_sub"], sub, int(s * 0.48), "ffffff", "000000",
                        y=y0 - h / 2 - b - s * 0.42, align=3, font=self.tpl["subtitle"]["font"],
                        x=xs(x0 - w / 2 - b), **mv)

        n_in = max(3, ex.frames(260))
        blink_from = max(first + n_in, loud_at - ex.frames(1000))
        put(first, first + n_in - 1, calm, dx=-(w + ex.w * 0.05), alpha=(100.0, 0.0),
            ease={"X": "強い減速", "透明度": "減速"})
        put(first + n_in, blink_from - 1, calm)
        step = max(2, ex.frames(150))
        for k, a in enumerate(range(blink_from, end + 1, step)):
            put(a, min(end, a + step - 1), alarm if k % 2 == 0 else calm)

    def to_tl(self, spans: list[Span], t: int) -> int | None:
        """元の時刻をタイムラインのフレームにする。詰めて消えた所なら、次に残っている所の頭にする。"""
        for sp in spans:
            if sp.src_start <= t <= sp.src_end:
                return sp.tl_start + self.ex.frames((t - sp.src_start) / self.speed)
            if t < sp.src_start:
                return sp.tl_start
        return None

    def style(self, u: Utterance, emo: dict, fs: int | None = None):
        """字幕1つの見た目。返り値は (感情の種類, 強さ, 強く出すか, 文字の色, 縁の色, 大きさ, 演出)。

        強く出すのは、感情が普段から min_power 以上跳ねた時か、喜び・怒り・しんみりが立った時。
        強く出すと、型の mood の色・大きさ・演出 (拡大・振動など) になる。"""
        st, fx = self.tpl["subtitle"], self.tpl["effects"]
        mood = mood_of(emo, self.base) if emo else "plain"
        power = intensity_of(emo, self.base) if (emo and self.base) else 0.0
        strong = mood != "plain" and (power >= fx["min_power"]
                                      or mood in ("joy", "anger", "sad"))
        # 大きい字幕が続くと山が目立たない。前の山から strong_gap_ms 空くまでは、
        # min_power の strong_override 倍 (既定 2.5) を超える時だけ大きくする
        gap = self.ex.frames(fx.get("strong_gap_ms", 0))
        if strong and fs is not None and gap:
            last = self.last_strong_f
            if last is not None and fs - last < gap and power < fx["min_power"] * fx.get("strong_override", 2.5):
                strong = False
            else:
                self.last_strong_f = fs
        spk = self.speakers.setdefault(u.speaker, len(self.speakers))
        theme = st["speaker_colors"][spk % len(st["speaker_colors"])]
        look = self.look if self.look != "scheme" else st.get("scheme", "fill")
        color, edge = LOOKS[look](theme, st["edge"])
        scale, effect = 1.0, None
        if strong and mood in self.tpl["mood"]:
            m = self.tpl["mood"][mood]
            color, edge, effect = m["color"], m["edge"], m["effect"]
            scale = min(st["max_scale"], m["scale"] * (1 + 0.06 * power))
        size = int(self.ex.w * st["size_w"] * scale)
        return mood, power, strong, color, edge, size, effect

    def lines(self, utts: list[Utterance], spans: list[Span], end_frame: int):
        """セリフごとに字幕を置く。セリフを画面に入る長さに区切り、区切りごとに感情で見た目を決める。
        聞き違いらしい短いセリフ (unsure) には字幕を出さない。"""
        ex, st = self.ex, self.tpl["subtitle"]
        lo, hi = spans[0].src_start, spans[-1].src_end
        starts = [self.to_tl(spans, max(u.start, lo)) for u in utts]
        for i, u in enumerate(utts):
            if unsure(u):
                continue
            us = self.to_tl(spans, max(u.start, lo))
            # 次のセリフまで間が空くなら、最後の字幕は消える動きで引っ込める
            nxt = next((f for f in starts[i + 1:] if f is not None), None)
            ue = self.to_tl(spans, min(u.end, hi))
            if us is None or ue is None or ue <= us:
                continue
            ue = min(ue, end_frame)
            # 強調して大きくなっても1行に入る字数にする
            # max_lines 行まで折ってよい (折る所は wrap が助詞の後ろを選ぶ)
            big = int(ex.w * st["size_w"] * st["max_scale"])
            per_line = int(ex.w * 0.92 / big)
            max_chars = max(4, min(st["max_chars"], per_line * st.get("max_lines", 1)))
            parts = u.chunks(max_chars, lo, hi, st["break_at"])
            for k, (s, cs, ce, toks) in enumerate(parts):
                fs = self.to_tl(spans, max(cs, lo, u.start)) or us
                # 次の区切りが出るまで今の字幕を残す。字幕がちらつかないように
                fe = (self.to_tl(spans, parts[k + 1][1]) or ue) - 1 if k + 1 < len(parts) else ue
                fs, fe = max(fs, us), min(fe, ue)
                if fe <= fs:
                    continue
                mood, power, strong, color, edge, size, effect = self.style(u, u.emotion_at(cs, ce), fs)
                gap = k + 1 == len(parts) and (nxt is None or nxt - fe > ex.frames(250))
                self.telop(s, toks, fs, fe, mood, power, strong, color, edge, size, leave=gap)
                self.fx(fs, fe, mood, power, strong, effect, cs)

    def telop(self, s, toks, fs, fe, mood, power, strong, color, edge, size, leave=False):
        """字幕1つを置く。見た目と出方は型から選ぶ。感情が出た字幕は縁を三重にし、
        帯を敷く時と敷かない時を混ぜる。強く出た所では画面を光らせる (設定で切れる)。"""
        ex, st, tp = self.ex, self.tpl["subtitle"], self.tpl["telop"]
        y = self.sub_y(size)
        body = wrap(s, size, ex.w)
        # 大事な語は keyword_scale 倍になるので、その分も見込んで幅に収める
        size = fit_size(body, size, ex.w, 0.9 / max(1.0, tp.get("keyword_scale", 1.0) ** 0.5))
        n_lines = body.count("\n") + 1
        longest = max(len(line) for line in body.split("\n"))

        # 大事な語だけ色と大きさを変える。AviUtl の制御文字 <#色> <s大きさ> を使う
        shown = body
        if tp["keyword"]:
            kwd = keyword_of(toks, allow_kana=strong)
            if kwd and kwd in body:
                kc = (tp.get("plain_keyword_color") if not strong else None) or tp["keyword_color"]
                kc = kc if kc != color else "ffffff"
                shown = body.replace(kwd, f"<#{kc}><s{int(size * tp['keyword_scale'])}>{kwd}<s><#>", 1)

        rot = 0.0
        if strong and tp["tilt"] and mood in ("excite", "joy"):
            rot = tp["tilt"] * (1 if self.tilt_i % 2 == 0 else -1)
            self.tilt_i += 1
        shake = int(min(10, 3 + power)) if (strong and tp["shake_text"]
                                            and mood in ("anger", "tense")) else 0
        outers = ([(tp["strong_outer"], tp["strong_outer_size"])]
                  if strong and tp["strong_outer"] and tp["strong_outer_size"] else [])
        font = st.get("strong_font") or st["font"] if strong else st["font"]
        kw = dict(y=y, align=st["align"], font=font, outer=tp["outer"],
                  outer_size=tp["outer_size"], rot=rot, shake=shake, outers=outers)

        band_color = None
        if strong and tp["band"] and mood in self.tpl["band_colors"] and self.strong_band:
            band_color, band_alpha = self.tpl["band_colors"][mood], tp["band_alpha"]
        elif not strong and self.look == "dark_band":
            band_color, band_alpha = "000000", 40  # 座布団
        entrance = self.strong_entrance if strong else self.entrance
        anim = self.anim(entrance, strong, fs, fe)
        # 消え方: 少し縮みながら速く薄くなる。出てくる動きと重ならない長さがある時だけ
        out_n = max(3, ex.frames(tp.get("leave_ms", 170)))
        if not leave or fe - fs < (anim[0] if anim else 0) + out_n + 4:
            out_n = 0
        hold_end = fe - out_n
        if band_color:
            bw = min(ex.w * 0.98, longest * size * 1.05 + size * 0.9)
            bh = n_lines * size * 1.3 + size * 0.3
            # 字幕は上揃え (align=1)。帯の中心は、字の並びの上下の真ん中に合わせる。
            # 行の高さは size × フォントの倍率で、字の真ん中が行のどこにあるかはフォントで違う
            cell = size / fontsize.REF * fontsize.line_ratio(font)
            mid = y + cell * (n_lines - 1) / 2 + cell * fontsize.center(font)
            band = dict(size=int(bw), aspect=-(1 - bh / bw) * 100, y=mid)
            t = fs
            if anim:  # 帯も字幕と一緒に出る。字より少し控えめに、広がりながら濃くなる
                n = anim[0]
                ex.shape(fs, fs + n - 1, LAYER["band"], 2, band_color, **band,
                         scale=(80.0, 100.0), alpha=(100.0, float(band_alpha)),
                         ease={"拡大率": "強い減速", "透明度": "減速"})
                t = fs + n
            ex.shape(t, hold_end, LAYER["band"], 2, band_color, **band, alpha=band_alpha)
            if out_n:
                ex.shape(hold_end + 1, fe, LAYER["band"], 2, band_color, **band,
                         scale=(100.0, 94.0), alpha=(float(band_alpha), 100.0),
                         ease={"拡大率": "加速", "透明度": "減速"})
        if strong and power >= tp["flash_power"]:
            ex.shape(fs, min(fe, fs + tp["flash_frames"] - 1), LAYER["flash"], 0, "ffffff",
                     alpha=35)

        if entrance == "type":
            ex.text(fs, hold_end, LAYER["sub"], shown, size, color, edge, cps=tp["reveal_cps"], **kw)
            self.leave_text(hold_end, fe, shown, size, color, edge, kw)
            return
        # 出方は、AviUtl2 のトラックバー移動 (aviutl2/@kirinuki.tra2) で動かす。
        # 出てくる間の1つと、止まっている1つに分ける
        t = fs
        if anim:
            n, s0, dx0, dy0, a0, ease = anim
            # 出てくる間の最後のコマで普段の姿に着く
            ex.text(fs, fs + n - 1, LAYER["sub"], shown, size, color, edge,
                    **{**kw, "x": (dx0 * size, 0.0), "y": (y + dy0 * size, y)},
                    scale=(100 * s0, 100.0), alpha=(a0, 0.0), ease=ease)
            t = fs + n
        ex.text(t, hold_end, LAYER["sub"], shown, size, color, edge, **kw)
        self.leave_text(hold_end, fe, shown, size, color, edge, kw)

    def leave_text(self, hold_end, fe, shown, size, color, edge, kw):
        """止まっている字幕の後ろに、消える動きを付ける。hold_end == fe なら何もしない。"""
        if fe <= hold_end:
            return
        y = kw["y"]
        self.ex.text(hold_end + 1, fe, LAYER["sub"], shown, size, color, edge,
                     **{**kw, "y": (y, y - size * 0.12)}, scale=(100.0, 94.0), alpha=(0.0, 100.0),
                     ease={"Y": "加速", "拡大率": "加速", "透明度": "減速"})

    def anim(self, entrance: str, strong: bool, fs: int, fe: int):
        """出方の (コマ数, 始めの拡大率, 横・縦のずれ, 始めの透明度, 動き方)。短すぎて動かせない字幕は None。"""
        ent = self.ENTRANCES.get(entrance)
        if not ent:
            return None
        ms, s0, (dx0, dy0), a0, ease = ent
        if entrance == "bounce":  # 弾み方は型で変えられる
            tp = self.tpl["telop"]
            s0 = tp["strong_bounce"] if strong else tp["bounce"]
        n = max(3, self.ex.frames(ms))
        if fe - fs <= n + 2:
            return None
        return n, s0, dx0, dy0, a0, ease

    def sub_y(self, size: int) -> float:
        """字幕の上端の位置 (画面の中心から)。below_video なら動画のすぐ下に置く。"""
        st = self.tpl["subtitle"]
        if st["y_ratio"] == "below_video":
            return self.video_bottom - self.ex.h / 2 + size * st.get("below_gap", 0.35)
        return self.ex.h * st["y_ratio"]

    def title(self, c: Clip, first: int, last: int, n: int):
        """タイトルを置く。auto なら story で LLM が付けたタイトル、無ければ山のセリフを引用して下書きを作る。大事な語は赤く大きくする。"""
        ex, t, st = self.ex, self.tpl["title"], self.tpl["subtitle"]
        size = int(ex.w * t["size_w"])
        font = t.get("font") or st["font"]
        if t.get("auto") and c.title:
            # story で LLM が付けたタイトル。配信のタイトルや流れを読んで、何の動画か分かる言葉にしてある
            quote = wrap(c.title, size, ex.w)
            if c.keyword and c.keyword in quote:
                quote = quote.replace(
                    c.keyword, f"<#{t['keyword_color']}><s{int(size * t['keyword_scale'])}>{c.keyword}<s><#>", 1)
            self.ex.title_cands.append([c.title])
            text = quote
        elif t.get("auto") and c.utterances and self.base:
            # 感情が強く、かつ書き起こしが確かなセリフを引用する。聞き違いをタイトルに出さないため
            def rank(u):
                """引用するセリフの順位。感情が強く、書き起こしの確からしさが高いほど上。"""
                p = intensity_of(u.emotion, self.base) if u.emotion else 0
                return p * u.confidence ** 3
            best = max(c.utterances, key=rank)
            # 引用はセリフを句点で文に分け、感情が強く、聞き違いの少ない文を1つ選ぶ。
            # 短すぎる文 (4字未満) は次の文とつなぐ。1行に入る字数の2倍を超えたら切る
            per_line = max(4, int(ex.w * 0.9 / size))
            sents, cur = [], []
            for tk in best.tokens:
                if tk[0] in PUNCT:
                    if len("".join(x[0] for x in cur)) >= 4:
                        sents.append(cur)
                        cur = []
                    continue
                cur.append(tk)
            if cur:
                sents.append(cur)

            def sent_rank(sn):
                """セリフの中の文の順位。その文の感情と、一番自信の低い単語で決める。"""
                emo = best.emotion_at(sn[0][1], sn[-1][2])
                p = intensity_of(emo, self.base) if emo else 0
                worst = min((x[3] for x in sn if len(x) > 3), default=1.0)
                return (p + 0.5) * worst ** 2
            # タイトルの別の案として、山のセリフ全体から文の候補を3つ控える (概要欄の下書きに出す)
            pool = []
            for u in c.utterances:
                cur2 = []
                for tk in u.tokens + [("。", 0, 0, 1.0)]:
                    if tk[0] in PUNCT:
                        if len("".join(x[0] for x in cur2)) >= 4:
                            emo = u.emotion_at(cur2[0][1], cur2[-1][2])
                            pw = intensity_of(emo, self.base) if emo else 0
                            wst = min((x[3] for x in cur2 if len(x) > 3), default=1.0)
                            pool.append(((pw + 0.5) * wst ** 2, "".join(x[0] for x in cur2)))
                            cur2 = []
                        continue
                    cur2.append(tk)
            seen = []
            for _, s in sorted(pool, reverse=True):
                if s not in seen:
                    seen.append(s)
            self.ex.title_cands.append(seen[:3])
            toks, n_chars = [], 0
            for tk in max(sents, key=sent_rank) if sents else []:
                if n_chars + len(tk[0]) > per_line * 2:
                    break
                toks.append(tk)
                n_chars += len(tk[0])
            quote = "".join(tk[0] for tk in toks) or best.text
            quote = wrap(quote, size, ex.w)
            kwd = keyword_of(toks, allow_kana=True)
            if kwd and kwd in quote:
                quote = quote.replace(
                    kwd, f"<#{t['keyword_color']}><s{int(size * t['keyword_scale'])}>{kwd}<s><#>", 1)
            prefix = t["prefix"].get(c.mood, t["prefix"].get("plain", ""))
            text = f"<s{int(size * 0.75)}>{prefix}<s>\n{quote}" if prefix else quote
        else:
            text = t["text"].format(mood_ja=MOOD_JA.get(c.mood, ""), n=n)
        if t.get("y_ratio") == "above_video":
            y, align = self.video_top / 2 - ex.h / 2, 4  # 動画より上の面の真ん中
        else:
            y, align = ex.h * t["y_ratio"], 1
        # 出方: 帯が先に広がり、少し遅れて字が弾んで出る
        n = max(3, ex.frames(t.get("entrance_ms", 320)))
        lag = max(1, n // 3)
        if t.get("band_color"):
            lines_n = text.count("\n") + 1
            bh = lines_n * size * 1.35 + size * 0.5
            band = dict(size=ex.w, aspect=-(1 - bh / ex.w) * 100, y=y if align == 4 else y + bh / 2)
            ex.shape(first, first + n - 1, LAYER["deco"], 2, t["band_color"], **band,
                     scale=(70.0, 100.0), alpha=(100.0, 0.0), ease={"拡大率": "強い減速", "透明度": "減速"})
            ex.shape(first + n, last, LAYER["deco"], 2, t["band_color"], **band)
        outer = self.tpl["telop"]["outer"] if t.get("outer", True) else None
        kw = dict(y=y, align=align, font=font, outer=outer, outer_size=self.tpl["telop"]["outer_size"])
        ex.text(first + lag, first + lag + n - 1, LAYER["title"], text, size, t["color"], t["edge"],
                **kw, scale=(60.0, 100.0), alpha=(100.0, 0.0), ease={"拡大率": "戻る", "透明度": "強い減速"})
        ex.text(first + lag + n, last, LAYER["title"], text, size, t["color"], t["edge"], **kw)

    def comment_cards(self, c: Clip, spans: list[Span], first: int, last: int):
        """配信者が答えるコメントを、動画の上の方に札で出す。読み上げたセリフがあれば、その少し前から
        セリフの終わりまで。無ければコメントが出た所から hold_ms。札は左から滑り込み、薄くなって消える。
        書いた人の名前は出さない。"""
        cf = self.tpl.get("comment", {})
        if not cf.get("enabled", True) or not c.comments:
            return
        ex = self.ex
        size = int(ex.w * cf.get("size_w", 0.045))
        by_idx = {u.idx: u for u in c.utterances}
        per = max(6, int(ex.w * 0.78 / size))
        n_in, n_out = max(3, ex.frames(240)), max(2, ex.frames(160))
        for cm in c.comments:
            u = by_idx.get(cm.read_by)
            if u:
                fs = self.to_tl(spans, max(u.start - cf.get("lead_ms", 600), spans[0].src_start))
                fe = self.to_tl(spans, min(u.end, spans[-1].src_end))
            else:
                fs = self.to_tl(spans, max(cm.ms, spans[0].src_start))
                fe = self.to_tl(spans, min(cm.ms + cf.get("hold_ms", 3500), spans[-1].src_end))
            fs = fs if fs is not None else first
            fe = min(fe if fe is not None else last, last)
            fe = max(fe, min(last, fs + ex.frames(cf.get("min_ms", 2000))))
            if fe - fs <= n_in + n_out:
                continue
            body = cm.text if len(cm.text) <= per * 2 else cm.text[:per * 2 - 1] + "…"
            body = body if len(body) <= per else body[:per] + "\n" + body[per:]
            lines_n = body.count("\n") + 1
            font = cf.get("font") or self.tpl["subtitle"]["font"]
            w = ex.w * 0.86
            # 行の高さはフォントで違う (LINE Seed は字の大きさの 1.6 倍)。見出しの行 (小さい字) も含めて測り、上下に余白
            h = size * fontsize.line_ratio(font) * (lines_n + 0.8) + size * 0.6
            y = self.video_top - ex.h / 2 + h / 2 + ex.h * cf.get("y_margin", 0.012)
            box = dict(size=w, aspect=-(1 - h / w) * 100, y=y)
            dx = -ex.w * 0.08
            # 出る: 左から滑り込む
            ex.shape(fs, fs + n_in - 1, LAYER["card_bg"], 2, cf.get("bg", "ffffff"), **box,
                     x=(dx, 0.0), alpha=(100.0, cf.get("bg_alpha", 8.0)), ease={"X": "強い減速", "透明度": "減速"})
            ex.shape(fs + n_in, fe - n_out, LAYER["card_bg"], 2, cf.get("bg", "ffffff"), **box,
                     alpha=cf.get("bg_alpha", 8.0))
            ex.shape(fe - n_out + 1, fe, LAYER["card_bg"], 2, cf.get("bg", "ffffff"), **box,
                     alpha=(cf.get("bg_alpha", 8.0), 100.0), ease={"透明度": "加速"})
            text = f"<s{int(size * 0.7)}><#{cf.get('label_color', '888888')}>{cf.get('label', 'コメント')}<#><s>\n{body}"
            # 文字は札の真ん中に揃える (上揃えだと、行の高さの見積もりがずれた分だけ下にはみ出す)
            kw = dict(y=y, align=4, font=font)
            col, edge = cf.get("color", "222222"), cf.get("edge", "ffffff")
            ex.text(fs, fs + n_in - 1, LAYER["card"], text, size, col, edge, **kw,
                    x=(dx, 0.0), alpha=(100.0, 0.0), ease={"X": "強い減速", "透明度": "減速"})
            ex.text(fs + n_in, fe - n_out, LAYER["card"], text, size, col, edge, **kw)
            ex.text(fe - n_out + 1, fe, LAYER["card"], text, size, col, edge, **kw,
                    alpha=(0.0, 100.0), ease={"透明度": "加速"})

    # 出方: (長さ ms, 始めの拡大率, 始めの横・縦のずれ (字の大きさ倍), 始めの透明度, 項目ごとの動き方)
    ENTRANCES = {
        "bounce": (270, 0.55, (0, 0), 100, {"拡大率": "戻る", "透明度": "強い減速"}),   # 小さく出て、行き過ぎて戻る
        "zoom_in": (220, 1.6, (0, 0), 80, {"拡大率": "強い減速", "透明度": "減速"}),     # 大きく出て、ゆっくり収まる
        "fade": (220, 0.96, (0, 0.12), 100, {"拡大率": "減速", "Y": "減速", "透明度": "減速"}),  # 少し下から浮かぶ
        "slide": (240, 1.0, (3.0, 0), 100, {"X": "強い減速", "透明度": "減速"}),        # 右から滑り込む
        "drop": (270, 1.0, (0, -1.2), 100, {"Y": "戻る", "透明度": "強い減速"}),
    }

    def fx(self, fs, fe, mood, power, strong, effect, t_ms):
        """動画への演出と効果音。video_fx が false なら動画は動かさず、効果音だけ置く。"""
        ex, fxt, se = self.ex, self.tpl["effects"], self.tpl["se"]
        video = self.effects and fxt.get("video_fx", True)
        if video and strong and effect == "zoom":
            ex.zoom(fs, fe, LAYER["fx"], rate=min(130.0, 112 + 5 * power))
        elif video and strong and effect == "shake":
            ex.shake(fs, fe, LAYER["fx"], power=int(min(16, 5 + 2 * power)))
        elif video and fxt["tempo_zoom"] and not strong:
            # 普段の区切りでも拡大率を変えて、画面を止めない
            rate = fxt["tempo_zoom"][(self.tempo_i + 1) % len(fxt["tempo_zoom"])]
            if rate != 100:
                ex.zoom(fs, fe, LAYER["fx"], rate=rate)
        if t_ms - self.last_se < se["min_gap_ms"]:
            return
        if strong:
            if self.put_se(mood, fs, LAYER["se"]):
                self.last_se = t_ms
        elif se["pop"]:
            # 普段の区切りは1つおきに短い音を鳴らす
            self.tempo_i += 1
            if self.tempo_i % 2 == 1 and self.put_se("pop", fs, LAYER["se"]):
                self.last_se = t_ms

    def put_se(self, kind: str, frame: int, layer: int, end_at: bool = False) -> bool:
        """効果音を置く。同じ種類に複数あれば順に使い回す。同じレイヤーで前の音と重なるなら置かない。
        end_at=True の時は frame で鳴り終わるように置く。"""
        files = self.se_files.get(kind)
        if not files:
            return False
        i = self.se_turn.get(kind, 0)
        self.se_turn[kind] = i + 1
        path, dur = files[i % len(files)]
        n = max(1, self.ex.frames(dur))
        s = max(1, frame - n + 1) if end_at else frame
        if s <= self.layer_end.get(layer, 0):
            return False
        self.ex.audio(s, s + n - 1, str(Path(path).resolve()), 0.0, None, layer,
                      linked=False, volume=self.tpl["se"]["volume"])
        self.layer_end[layer] = s + n - 1
        return True

    def clip(self, n: int, c: Clip):
        """切り抜き1本を置く (流れはファイルの頭に書いた通り)。返り値は (最初のフレーム, 最後のフレーム, 範囲)。"""
        ex, tpl = self.ex, self.tpl
        clip_first = self.cursor

        # 冒頭で一番強いセリフを先に見せる
        hk = tpl["hook"]
        if hk["enabled"] and c.utterances and self.base:
            best = max(c.utterances, key=lambda u: intensity_of(u.emotion, self.base)
                       if u.emotion and not unsure(u) else 0)
            if best.emotion and intensity_of(best.emotion, self.base) >= hk["min_intensity"]:
                lo, hi = best.start - 150, min(best.end + 150, best.start + hk["max_ms"])
                sp = jetcut_spans([best], tpl, lo, hi)
                f, e = self.place(sp)
                self.put_se("hook", f, LAYER["se2"])
                self.last_se = -10**9
                self.lines([best], sp, e)
                self.last_se = -10**9  # 本編の同じセリフでも鳴らす

        spans = jetcut_spans(c.utterances, tpl, c.start, c.end, media=self.file)
        self.loud_parts = []
        body_first, body_last = self.place(spans)
        self.lines(c.utterances, spans, body_last)
        self.comment_cards(c, spans, body_first, body_last)
        self.volume_warning(clip_first, body_last)
        self.put_se("end", body_last, LAYER["se2"], end_at=True)

        if self.panel:
            ex.shape(clip_first, body_last, LAYER["bg"], 0, self.panel)
        cr = tpl.get("credit", {})
        if cr.get("enabled") and tpl["source"].get("title"):
            # 一番下に出典を小さく出す。配信者のガイドラインで出典の明記を求められる事が多い
            # 配信のタイトルは長いので、2行までに折り、入らない分は「…」で切る
            csize = int(ex.w * cr["size_w"])
            per = max(10, int(ex.w * 0.80 / csize))  # 描く時は字の大きさより少し広がるので、幅に余裕を持たせる
            ctext = credit_lines(cr["text"].format(**tpl["source"]), per)
            ex.text(clip_first, body_last, LAYER["deco"], ctext,
                    csize, cr["color"], cr["edge"], y=ex.h * cr["y_ratio"],
                    align=4, font=tpl["subtitle"]["font"])
        if tpl["title"]["enabled"]:
            self.title(c, clip_first, body_last, n)
        return clip_first, body_last, spans


def _cw(ch: str) -> float:
    """字の幅 (全角を 1 として)。"""
    # 英字は全角の半分より少し広い
    return 0.62 if ord(ch) < 0x2E80 or "｡" <= ch <= "ﾟ" else 1.0


def credit_lines(text: str, per: int) -> str:
    """出典を全角 per 字分の幅で2行までに折る。英単語の途中では折らず、入らない分は「…」で切る。"""
    def cut(t: str, room: float) -> int:
        """t の頭から、幅 room に入る字数。"""
        w, i = 0.0, 0
        while i < len(t) and w + _cw(t[i]) <= room:
            w += _cw(t[i])
            i += 1
        word = lambda ch: ch.isascii() and ch.isprintable() and ch not in " ("  # 「Record:」の「:」も単語に付ける
        if 0 < i < len(t) and word(t[i]) and word(t[i - 1]):
            j = max(t.rfind(" ", 0, i), t.rfind("(", 0, i), t.rfind("（", 0, i))
            if j > i // 2:  # 戻りすぎるなら単語の途中でも折る
                i = j + (1 if t[j] == " " else 0)
        while 1 < i < len(t) and t[i] in "ー、。」）)っゃゅょぁぃぅぇぉッャュョァィゥェォ":  # 行の頭に来ない字
            i -= 1
        return i

    if sum(map(_cw, text)) <= per:
        return text
    i = cut(text, per)
    first, rest = text[:i].rstrip(), text[i:].lstrip()
    if sum(map(_cw, rest)) > per:
        rest = rest[:cut(rest, per - 1)].rstrip() + "…"
    return first + "\n" + rest


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def build(clips: list[Clip], media: Path, src_w: int, src_h: int, rate: int, scale: int,
          tpl: dict, base=None, effects: bool = True, se_files: dict | None = None,
          audio: Path | None = None):
    """切り抜きを順にタイムラインに置き、(ExoWriter, 切り抜きごとの (最初, 最後, 範囲)) を返す。
    書き出しの大きさは型の layout (縦長なら 1080x1920)。0 なら元の動画の大きさ。
    audio は元の配信の音だけを抜き出したファイル (無ければ動画から読む)。"""
    lay = tpl["layout"]
    w, h = lay["width"] or src_w, lay["height"] or src_h
    ex = ExoWriter(w, h, rate, scale)
    b = Builder(ex, str(media.resolve()), (src_w, src_h), tpl, base, se_files, effects,
                audio_file=str(audio.resolve()) if audio else None)
    placed = [b.clip(n, c) for n, c in enumerate(clips, 1)]
    return ex, placed
