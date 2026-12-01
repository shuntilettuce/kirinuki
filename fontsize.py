"""フォントごとの大きさと字の位置の違いを読み、AviUtl2 に書く値を揃える。

AviUtl2 のテキストの「サイズ」は字の大きさ (em) を指す。型の大きさは源泉丸ゴシックの行の高さ
(字の大きさの 1.12 倍) で決めてあるので、AviUtl2 には「型のサイズ / 1.12」を字の大きさとして書く。
"""
from __future__ import annotations

import functools
import os
from pathlib import Path

REF = 1.12  # 源泉丸ゴシックの 行の高さ / 字の大きさ


_JA: dict[str, str] = {}  # 英語のフォント名 → 日本語の呼び名 (AviUtl2 はこちらで探す)


@functools.lru_cache(maxsize=1)
def _table() -> dict[str, tuple[float, float, int]]:
    """フォント名 → (行の高さ / 字の大きさ, 字の真ん中が行の上から何割の所にあるか, 太さ)。"""
    try:
        import logging

        from fontTools.ttLib import TTCollection, TTFont
        logging.getLogger("fontTools").setLevel(logging.ERROR)
    except ImportError:
        return {}
    dirs = [Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts"]
    out: dict[str, tuple[float, float, int]] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for p in d.iterdir():
            ext = p.suffix.lower()
            if ext not in (".ttf", ".otf", ".ttc"):
                continue
            try:
                fonts = TTCollection(str(p)).fonts if ext == ".ttc" else [TTFont(str(p), lazy=True)]
            except Exception:
                continue
            for f in fonts:
                try:
                    upm = f["head"].unitsPerEm
                    os2 = f["OS/2"]
                    cell = os2.usWinAscent + os2.usWinDescent
                    names = [r.toUnicode() for r in f["name"].names if r.nameID in (1, 4, 16)]
                    _remember_ja(f)
                    if not any(n not in out for n in names):
                        continue
                    out_v = (cell / upm, _center(f, os2.usWinAscent, cell), os2.usWeightClass)
                    for n in names:
                        out.setdefault(n, out_v)
                except Exception:
                    continue
    return out


def _center(f, ascent: int, cell: int) -> float:
    """かな・漢字の上下の真ん中が、行の上端から行の高さの何割の所にあるか。"""
    from fontTools.pens.boundsPen import BoundsPen
    gs = f.getGlyphSet()
    cmap = f.getBestCmap() or {}
    ys = []
    for ch in "国あ字":
        g = cmap.get(ord(ch))
        if not g:
            continue
        pen = BoundsPen(gs)
        gs[g].draw(pen)
        if pen.bounds:
            ys.append((pen.bounds[1] + pen.bounds[3]) / 2)
    if not ys:
        return 0.5
    return (ascent - sum(ys) / len(ys)) / cell


def center(font: str) -> float:
    """字の真ん中が、行の上端から行の高さの何割の所にあるか。分からないフォントは 0.5。"""
    r = _table().get(font)
    return r[1] if r else 0.5


# 太さの欄は 400 (標準) だが、見た目が極太のフォント
LOOKS_HEAVY = {"Dela Gothic One"}


def heavy(font: str) -> bool:
    """もともと太いフォント (太さ 700 以上) か。太いフォントに太字を重ねると字が潰れるので、太字にしない。"""
    if font in LOOKS_HEAVY:
        return True
    r = _table().get(font)
    return bool(r) and r[2] >= 700


def line_ratio(font: str) -> float:
    """行の高さ / 字の大きさ。分からないフォントは源泉丸ゴシックと同じとみなす。"""
    r = _table().get(font)
    return r[0] if r else REF


def _remember_ja(f) -> None:
    """フォントの名前表から、英語の呼び名と日本語の呼び名 (言語 0x411) の組を覚える。"""
    by = {}
    for r in f["name"].names:
        if r.nameID not in (1, 4) or r.platformID != 3:
            continue
        lang = "ja" if r.langID == 0x411 else ("en" if r.langID == 0x409 else None)
        if lang:
            by.setdefault((r.nameID, lang), r.toUnicode())
    for nid in (1, 4):
        en, ja = by.get((nid, "en")), by.get((nid, "ja"))
        if en and ja:
            _JA.setdefault(en, ja)


def aviutl_name(font: str) -> str:
    """AviUtl2 に書くフォント名。日本語の呼び名があればそれ、なければそのまま。"""
    _table()
    return _JA.get(font, font)
