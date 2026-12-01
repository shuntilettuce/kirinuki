"""配信のコメント (YouTube のチャットのリプレイ) を読み、配信者が読み上げたコメントを探す。

コメントは yt-dlp の --write-subs --sub-langs live_chat で <動画>.live_chat.json として取れる。
雑談配信では、配信者がコメントを読んで答える所が見どころになりやすい。切り抜きにそのコメントを出すと、
何に答えているのかが分かる。

読み上げたかどうかは、コメントの後 READ_WINDOW_MS 以内のセリフ (AmiVoice の書き起こし) に、
コメントと同じ文字の並びがどれだけ入っているかで決める。書き起こしは聞き違いがあるので、完全一致は求めない。

切り抜きに出すのはコメントの文だけで、書いた人の名前は出さない。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import highlight as hl

READ_WINDOW_MS = 120_000  # コメントが出てから読まれるまでの最大の遅れ


@dataclass
class Comment:
    """コメント1件。書いた人の名前は読まない (切り抜きに出さないので、持たない)。"""
    idx: int           # 通し番号。LLM には {c番号} の形で見せ、答えの comments にこの番号が返る
    ms: int            # 配信の頭からの時刻 (コメントが出た時)
    text: str
    read_by: int = -1  # 読み上げたセリフの番号 (無ければ -1)


def path_of(media: Path) -> Path:
    """動画の横に置くチャットのリプレイの場所。"""
    return media.with_suffix(".live_chat.json")


def load(path: Path) -> list[Comment]:
    """yt-dlp の live_chat.json (1行に1つの JSON) を読む。普通のコメントだけ、絵文字は外す。"""
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        r = d.get("replayChatItemAction", {})
        ms = int(r.get("videoOffsetTimeMsec", 0))
        for a in r.get("actions", []):
            it = a.get("addChatItemAction", {}).get("item", {})
            v = it.get("liveChatTextMessageRenderer") or it.get("liveChatPaidMessageRenderer")
            if not v:
                continue
            text = "".join(x.get("text", "") for x in v.get("message", {}).get("runs", [])).strip()
            text = re.sub(r"https?://\S+", "", text).strip()
            if text:
                out.append(Comment(len(out), ms, text))
    return out


def _norm(s: str) -> str:
    """比べる前に、記号・空白・長音を外し、カタカナをひらがなにする。"""
    s = re.sub(r"[\s、。！？!?「」『』（）()…・ー〜~wｗW]", "", s)
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def _overlap(a: str, b: str) -> float:
    """a の文字2つ組のうち、b にも出る割合 (0〜1)。"""
    a, b = _norm(a), _norm(b)
    grams = {a[i:i + 2] for i in range(len(a) - 1)}
    if not grams:
        return 0.0
    return sum(g in b for g in grams) / len(grams)


def find_read(comments: list[Comment], utts: list[hl.Utterance], min_overlap: float = 0.5) -> None:
    """コメントごとに、配信者が読み上げたセリフを探して read_by に入れる。
    挨拶 (こんばんは等) のような短いコメントは読んでも話の筋にならないので、6字未満は見ない。"""
    for c in comments:
        if len(_norm(c.text)) < 6:
            continue
        near = [u for u in utts if c.ms <= u.start <= c.ms + READ_WINDOW_MS and u.text]
        best = max(near, key=lambda u: _overlap(c.text, u.text), default=None)
        if best and _overlap(c.text, best.text) >= min_overlap:
            c.read_by = best.idx
