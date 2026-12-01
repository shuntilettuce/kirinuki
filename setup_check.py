"""ツールを動かす前に、足りない物が無いかを調べる。足りない物は、直し方と一緒に画面に出す。

調べる物:
  - ffmpeg と yt-dlp
  - AmiVoice の APPKEY と、LLM (OpenCode か Claude API のキー)
  - 型が使うフォント (Windows に入っているか)
  - AviUtl2 の移動スクリプト (@kirinuki.tra2)。無ければ AviUtl2 のスクリプトの場所へ写す
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent

# 型のフォントの入れ先。フォントの使用条件.md と同じ配布元
FONT_PAGES = {
    "LINE Seed JP": "https://seed.line.me/index_jp.html",
    "GenSenRounded2": "https://github.com/ButTaiwan/gensen-font/releases",
    "Genkaimincho": "https://moji-waku.com/genkai/",
    "Hachi Maru Pop": "https://fonts.google.com/specimen/Hachi+Maru+Pop",
    "Shippori Mincho B1": "https://fonts.google.com/specimen/Shippori+Mincho+B1",
    "Dela Gothic One": "https://fonts.google.com/specimen/Dela+Gothic+One",
    "コーポレート・ロゴ": "https://logotype.jp/font-corpmaru.html",
}


def _font_names(path: Path) -> set[str]:
    """フォントファイル (ttf/otf/ttc) の name 表にある、ファミリー名と正式名を全部の言語で返す。"""
    import struct
    names: set[str] = set()
    try:
        data = path.read_bytes()
    except OSError:
        return names
    offsets = [0]
    if data[:4] == b"ttcf":
        n = struct.unpack(">I", data[8:12])[0]
        offsets = list(struct.unpack(f">{n}I", data[12:12 + 4 * n]))
    for off in offsets:
        try:
            num = struct.unpack(">H", data[off + 4:off + 6])[0]
            for i in range(num):
                tag, _, toff, _ = struct.unpack(">4sIII", data[off + 12 + 16 * i:off + 28 + 16 * i])
                if tag != b"name":
                    continue
                _, count, sto = struct.unpack(">HHH", data[toff:toff + 6])
                for j in range(count):
                    pid, eid, _, nid, ln, so = struct.unpack(">6H", data[toff + 6 + 12 * j:toff + 18 + 12 * j])
                    if nid not in (1, 4, 16, 21):
                        continue
                    raw = data[toff + sto + so:toff + sto + so + ln]
                    try:
                        s = raw.decode("utf-16-be") if pid in (0, 3) else raw.decode("latin-1")
                    except UnicodeDecodeError:
                        continue
                    names.add(s.strip())
        except struct.error:
            continue
    return names


def installed_fonts() -> set[str]:
    """Windows に入っているフォントの名前。全部の言語の名前を集める (日本語の Windows では、
    「源泉丸ゴシック」のように日本語の名前しか一覧に出ない物があるが、型には英語の名前で書いてある)。"""
    dirs = [Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts"]
    names: set[str] = set()
    for d in dirs:
        if d.is_dir():
            for f in d.iterdir():
                if f.suffix.lower() in (".ttf", ".otf", ".ttc"):
                    names |= _font_names(f)
    return names


def font_ok(name: str, have: set[str]) -> bool:
    """型のフォント名が入っているか。「ファミリー名 太さ」の書き方も、ファミリー名だけでも当たりにする。"""
    if name in have:
        return True
    return any(name.startswith(h + " ") for h in have if len(h) >= 6)


def template_fonts() -> set[str]:
    """型 (template*.json) が使うフォントの名前。"""
    out: set[str] = set()

    def walk(x):
        """JSON の中を全部たどり、"font" の値を集める。"""
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "font" and isinstance(v, str):
                    out.add(v)
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    for f in HERE.glob("template*.json"):
        walk(json.loads(f.read_text(encoding="utf-8")))
    return out


def missing_fonts() -> list[dict]:
    """型が使うのに入っていないフォントと、その配布ページ。"""
    have = installed_fonts()
    out = []
    for name in sorted(template_fonts()):
        if font_ok(name, have):
            continue
        page = next((u for k, u in FONT_PAGES.items() if name.startswith(k)), "")
        out.append({"name": name, "page": page})
    return out


def aviutl2_script_dirs() -> list[Path]:
    """AviUtl2 がスクリプトを読む場所。普通に入れた時は ProgramData、持ち運び版は本体の横の data。"""
    dirs = []
    pd = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "aviutl2"
    if pd.is_dir():
        dirs.append(pd / "Script")
    for exe_dir in (Path(r"C:\Program Files\AviUtl2"), Path(os.environ.get("LOCALAPPDATA", "")) / "AviUtl2"):
        if (exe_dir / "data").is_dir():
            dirs.append(exe_dir / "data" / "Script")
    return dirs


def install_script() -> tuple[bool, str]:
    """@kirinuki.tra2 を AviUtl2 のスクリプトの場所へ写す。中身が同じなら何もしない。"""
    src = HERE / "aviutl2" / "@kirinuki.tra2"
    dirs = aviutl2_script_dirs()
    if not dirs:
        return False, "AviUtl2 が見つからない"
    for d in dirs:
        dst = d / src.name
        if dst.exists() and dst.read_bytes() == src.read_bytes():
            continue
        try:
            d.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        except OSError as e:
            return False, f"{d} に写せない ({e.strerror})"
    return True, ""


def check(env: dict, opencode_ok: bool) -> list[dict]:
    """足りない物の一覧。項目ごとに ok と、足りない時の直し方 (how) を返す。"""
    path = env.get("PATH")
    items = []
    items.append({"name": "ffmpeg", "ok": bool(shutil.which("ffmpeg", path=path) and shutil.which("ffprobe", path=path)),
                  "how": "「はじめる.bat」を開き直すと入ります"})
    items.append({"name": "yt-dlp", "ok": importlib.util.find_spec("yt_dlp") is not None or bool(shutil.which("yt-dlp", path=path)),
                  "how": "「はじめる.bat」を開き直すと入ります"})
    items.append({"name": "AmiVoice の APPKEY", "ok": bool(env.get("AMIVOICE_APPKEY")),
                  "how": "下の「設定」に入れてください", "setting": "amivoice_appkey"})
    items.append({"name": "LLM", "ok": opencode_ok or bool(env.get("ANTHROPIC_API_KEY")),
                  "how": "下の「設定」に Claude API のキーを入れてください", "setting": "anthropic_api_key"})
    ok, why = install_script()
    items.append({"name": "AviUtl2 の動きのスクリプト", "ok": ok,
                  "how": why + "。AviUtl2 を入れてから、この画面を開き直してください" if not ok else ""})
    fonts = missing_fonts()
    items.append({"name": "字幕のフォント", "ok": not fonts, "fonts": fonts,
                  "how": "次のフォントを入れて、AviUtl2 を開き直してください。入れなくても作れますが、字幕が別のフォントになります"})
    return items


if __name__ == "__main__":
    for it in check(dict(os.environ), opencode_ok=True):
        print("OK " if it["ok"] else "NG ", it["name"], "" if it["ok"] else it.get("how", ""), it.get("fonts", ""))
