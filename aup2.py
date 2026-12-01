"""書き出した .exo を AviUtl2 (AviUtl ExEdit2) のプロジェクト (.aup2) に置き換える。

AviUtl2 は古い .exo を読めるが、説明書に「様々な仕様の違いがあるので正しく読めない部分が多い」とあるので、
.aup2 を直に書く。書式は AviUtl2 2.00 が保存したファイルと、同梱の説明書・言語ファイルに合わせた:
- UTF-8 (BOM なし)、改行は CRLF
- [project] → [scene.0] → オブジェクトごとに [番号] と [番号.効果の番号]
- レイヤーとフレームは 0 から数える。frame=開始,終了 (終了も含む)
- 効果の並びは「素材 (動画ファイル・テキストなど) → フィルタ → 描画 (標準描画・映像再生など)」
- 動画と音声の再生位置は秒で「開始,終了,再生範囲,0」
- テキストは UTF-8 のまま書き、改行は \\n、\\ は \\\\ にする。制御文字 <#色> <s大きさ> は AviUtl2 でも使える

使い方: python aup2.py 入力.exo [出力.aup2]
"""
from __future__ import annotations

import sys
from pathlib import Path

import fontsize

DECO = ["標準文字", "影付き文字", "影付き文字(薄)", "縁取り文字", "縁取り文字(細)"]
ALIGN = ["左寄せ[上]", "中央揃え[上]", "右寄せ[上]", "左寄せ[中]", "中央揃え[中]", "右寄せ[中]",
         "左寄せ[下]", "中央揃え[下]", "右寄せ[下]"]
FIGURE = ["背景", "円", "四角形", "三角形", "五角形", "六角形", "星型"]


def parse_exo(path: Path) -> tuple[dict, list[tuple[dict, list[dict]]]]:
    """exo を読み、[exedit] の値と、オブジェクトごとの (本体, 効果の並び) を返す。"""
    head, objs, cur = {}, {}, None
    for line in path.read_text(encoding="cp932").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("["):
            name = line[1:-1]
            if name == "exedit":
                cur = head
            elif "." in name:
                o, e = name.split(".")
                cur = {}
                objs.setdefault(int(o), [{}, {}])[1][int(e)] = cur
            else:
                cur = objs.setdefault(int(name), [{}, {}])[0]
            continue
        k, _, v = line.partition("=")
        cur[k] = v
    return head, [(o, [fx[i] for i in sorted(fx)]) for _, (o, fx) in sorted(objs.items())]


def num(v, nd=2) -> str:
    """数を小数 nd 桁の文字にする (AviUtl2 が保存する形に合わせる)。"""
    return f"{float(v):.{nd}f}"


def text_of(hexs: str) -> str:
    """exo のテキスト (UTF-16LE を16進にした物) を、aup2 の1行の文字に戻す。"""
    s = bytes.fromhex(hexs).decode("utf-16-le").split("\x00")[0]
    return s.replace("\\", "\\\\").replace("\r\n", "\\n").replace("\n", "\\n")


def track(fx: dict, key: str, default, nd: int = 2) -> str:
    """トラックバーの値。exo の「始め,終わり,1」(直線移動) は AviUtl2 の「始め,終わり,移動方法,0」にする。
    exo.py が _ease に残した動き方は、aviutl2/@kirinuki.tra2 の「名前@kirinuki」で動かす。"""
    v = str(fx.get(key, default))
    if "," not in v:
        return num(v, nd)
    a, b = v.split(",")[:2]
    ease = dict(p.split(":") for p in fx.get("_ease", "").split(",") if ":" in p)
    mode = f"{ease[key]}@kirinuki" if key in ease else "直線移動"
    return f"{num(a, nd)},{num(b, nd)},{mode},0"


def draw(fx: dict, name: str = "標準描画", sound: bool = False) -> list[tuple[str, str]]:
    """位置・拡大率・透明度などの描画の効果。動画ファイルの後ろでは「映像再生」、それ以外は「標準描画」。"""
    kv = [("effect.name", name), ("X", track(fx, "X", 0)), ("Y", track(fx, "Y", 0)),
          ("Z", num(fx.get("Z", 0))), ("Group", "1"), ("中心X", "0.00"), ("中心Y", "0.00"),
          ("中心Z", "0.00"), ("X軸回転", "0.00"), ("Y軸回転", "0.00"),
          ("Z軸回転", num(fx.get("回転", 0))), ("拡大率", track(fx, "拡大率", 100, 3)),
          ("縦横比", "0.000"), ("透明度", track(fx, "透明度", 0)), ("合成モード", "通常")]
    if sound:
        # 音は別の音声オブジェクトから出す。
        # AviUtl2 は「音声付き=0」でも動画ファイルの音を鳴らす。二重に鳴らないよう、音量を 0 にする
        kv += [("音量", "0.00"), ("左右", "0.00")]
    return kv


def convert(fx: dict, head: dict, obj: dict) -> list[tuple[str, str]] | None:
    """exo の効果1つを aup2 の効果に置き換える。置き換えられない物は None。"""
    rate = int(head["rate"]) / int(head.get("scale", 1))
    n = fx.get("_name")
    length = int(obj["end"]) - int(obj["start"]) + 1
    if n in ("動画ファイル", "音声ファイル"):
        speed = float(fx.get("再生速度", 100))
        if n == "動画ファイル":  # exo は元動画のフレーム番号 (1 から)
            st = (float(fx["再生位置"]) - 1) / rate
        else:  # 音声は秒
            st = float(fx["再生位置"])
        en = st + length / rate * speed / 100
        kv = [("effect.name", n), ("再生位置", f"{st:.3f},{en:.3f},再生範囲,0"),
              ("再生速度", num(speed)), ("ファイル", fx["file"]), ("トラック", "0"), ("ループ再生", "0")]
        if n == "動画ファイル":
            kv += [("音声付き", "0"), ("YUV", "")]
        return kv
    if n == "テキスト":
        return [("effect.name", "テキスト"), ("サイズ", num(fx["サイズ"])), ("字間", "0.00"),
                ("行間", "0.00"), ("表示速度", num(fx.get("表示速度", 0))), ("フォント", fontsize.aviutl_name(fx["font"])),
                ("文字色", fx["color"]), ("影・縁色", fx.get("color2", "000000")),
                ("文字装飾", DECO[int(fx.get("type", 0))]), ("文字揃え", ALIGN[int(fx.get("align", 0))]),
                ("B", fx.get("B", "0")), ("I", fx.get("I", "0")), ("テキスト", text_of(fx["text"])),
                ("文字毎に個別オブジェクト", "0"), ("自動スクロール", "0"), ("移動座標上に表示", "0"),
                ("オブジェクトの長さを自動調節", "0")]
    if n == "図形":
        return [("effect.name", "図形"), ("図形の種類", FIGURE[int(fx.get("type", 0))]),
                ("サイズ", num(fx.get("サイズ", 100))), ("縦横比", num(fx.get("縦横比", 0))),
                ("ライン幅", num(fx.get("ライン幅", 4000))), ("色", fx.get("color", "ffffff"))]
    if n == "縁取り":
        return [("effect.name", "縁取り"), ("サイズ", num(fx["サイズ"])), ("ぼかし", num(fx.get("ぼかし", 0))),
                ("縁色", fx.get("color", "000000")), ("パターン画像", "")]
    if n == "振動":
        return [("effect.name", "振動"), ("X", num(fx["X"])), ("Y", num(fx["Y"])), ("Z", num(fx.get("Z", 0))),
                ("周期", num(fx.get("周期", 1))), ("ランダムに強さを変える", fx.get("ランダムに強さを変える", "1")),
                ("複雑に振動", fx.get("複雑に振動", "0"))]
    if n == "拡大率":
        return [("effect.name", "拡大率"), ("拡大率", num(fx.get("拡大率", 100), 3)),
                ("X", num(fx.get("X", 100), 3)), ("Y", num(fx.get("Y", 100), 3))]
    if n == "ぼかし":
        return [("effect.name", "ぼかし"), ("範囲", num(fx.get("範囲", 5))), ("縦横比", num(fx.get("縦横比", 0))),
                ("光の強さ", num(fx.get("光の強さ", 0))), ("サイズ固定", fx.get("サイズ固定", "0"))]
    return None


def exo_to_aup2(src: Path, out: Path) -> Path:
    """.exo を読み、オブジェクトごとに効果を置き換えて .aup2 に書く。
    レイヤーとフレームは exo が 1 から、aup2 が 0 から数えるので 1 引く。
    動画ファイルの場所は exo に書いてある物 (絶対パス) をそのまま使う。"""
    head, objs = parse_exo(src)
    rate, scale = int(head["rate"]), int(head.get("scale", 1))
    lines = ["[project]", "version=2002600", f"file={out.resolve()}", "display.scene=0", "preview.scene=0",
             "[scene.0]", "scene=0", "name=Root", f"video.width={head['width']}",
             f"video.height={head['height']}", f"video.rate={rate}", f"video.scale={scale}",
             "video.background=", f"audio.rate={head.get('audio_rate', 44100)}", "cursor.frame=0",
             "cursor.layer=0", "preview.frame=0", "display.frame=0", "display.layer=0", "display.zoom=10000",
             "display.order=0", "display.camera=", "display.grid.x=16,-16", "display.grid.y=16,-16",
             "display.grid.width=200", "display.grid.height=200", "display.grid.step=200.000000",
             "display.grid.range=10000.000000", "display.tempo.bpm=120.000000", "display.tempo.beat=4",
             "display.tempo.offset=0.000000"]
    k = 0
    skipped: dict[str, int] = {}
    for obj, fxs in objs:
        effects = []
        for fx in fxs:
            n = fx.get("_name")
            if n == "標準描画":
                effects.append(draw(fx, "映像再生" if fxs[0].get("_name") == "動画ファイル" else "標準描画",
                                    sound=fxs[0].get("_name") == "動画ファイル"))
            elif n == "標準再生":
                effects.append([("effect.name", "音声再生"), ("音量", num(fx.get("音量", 100))),
                                ("左右", num(fx.get("左右", 0)))])
            else:
                kv = convert(fx, head, obj)
                if kv is None:
                    skipped[n] = skipped.get(n, 0) + 1
                    continue
                effects.append(kv)
        if not effects:
            continue
        lines += [f"[{k}]", f"layer={int(obj['layer']) - 1}",
                  f"frame={int(obj['start']) - 1},{int(obj['end']) - 1}"]
        for m, kv in enumerate(effects):
            lines.append(f"[{k}.{m}]")
            lines += [f"{a}={b}" for a, b in kv]
        k += 1
    out.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))
    if skipped:
        print("AviUtl2 に置き換えなかった効果:", ", ".join(f"{n} {c}個" for n, c in skipped.items()))
    return out


if __name__ == "__main__":
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else src.with_suffix(".aup2")
    print("書き出し:", exo_to_aup2(src, dst))
