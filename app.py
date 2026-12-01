"""配信の URL を入れると、切り抜きの AviUtl2 プロジェクト (.aup2) を書き出す画面。

  python app.py               # ブラウザで http://127.0.0.1:8765 が開く
  python app.py --no-browser  # ブラウザを開かずに待つ

中でやる事は、次のコマンドを順に動かすのと同じ。

  1. yt-dlp で動画とチャットのリプレイを取る
  2. kirinuki.py recognize  (AmiVoice に丸ごと送る)
  3. kirinuki.py story      (LLM が場面・範囲・タイトルを決める)
  4. kirinuki.py refine     (選んだ場面のセリフを単語登録付きで送り直す)
  5. kirinuki.py build --clip N  (1本ずつ .aup2 を書き出す)

できた .aup2 は、ドキュメントの中の「切り抜き」フォルダに、配信のタイトルのフォルダを作って置く。同じ配信をもう一度作ると、前の物と入れ替わる。
途中のファイルは %LOCALAPPDATA%/kirinuki/work/<動画ID>/ に置く。動画・チャット・1回目の書き起こしは使い回すので、
同じ配信の2回目以降は AmiVoice に丸ごと送り直さない。LLM の評価は、ツールを直した後は自動で作り直す。

キーは画面の「設定」から入れる。%APPDATA%/kirinuki/settings.json に置き、画面には出さない。
環境変数 AMIVOICE_APPKEY・ANTHROPIC_API_KEY があれば、それも使う。
"""
from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import setup_check  # noqa: E402

# 作業用のファイル (動画・書き起こし・LLM の評価) の置き場所。短い場所にしておく。
# AviUtl2 の動画読み込み (L-SMASH Works) は、動画の場所の \ を _ にした名前で索引ファイルを作る。
# 動画の場所が長いと索引ファイルの名前が Windows の上限 (259字) を超え、映像が出なくなる
WORK = Path(os.environ.get("KIRINUKI_WORK") or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "kirinuki" / "work")
SETTINGS = Path(os.environ.get("APPDATA") or Path.home()) / "kirinuki" / "settings.json"
PORT = 8765
PY = [sys.executable, "-X", "utf8"]
# PYTHONUNBUFFERED: 途中の出力をすぐ画面のログに流す (溜めると、止まったように見える)
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
# OpenCode が無い時に Claude API で使うモデル
CLAUDE_MODEL = "claude-sonnet-5-5"
# 画面から入れられるキーと、渡す環境変数
KEYS = {"amivoice_appkey": "AMIVOICE_APPKEY", "anthropic_api_key": "ANTHROPIC_API_KEY"}


def documents() -> Path:
    """ドキュメントの場所。OneDrive に移している時もあるので、Windows に聞く。"""
    try:
        class GUID(ctypes.Structure):
            _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16),
                        ("d", ctypes.c_ubyte * 8)]
        g = GUID(0xFDD39AD0, 0x238F, 0x46AF, (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7))
        p = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(p)) == 0:
            return Path(p.value)
    except (AttributeError, OSError):
        pass
    return Path.home() / "Documents"


OUT_ROOT = Path(os.environ.get("KIRINUKI_OUT") or documents() / "切り抜き")


# ---------------------------------------------------------------------------
# 設定・置き場所・外の道具
# ---------------------------------------------------------------------------

def load_settings() -> dict:
    """画面から保存したキー。無ければ空。"""
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def apply_settings():
    """保存したキーを、ツールの中で動かすコマンドに渡す。"""
    s = load_settings()
    for k, env in KEYS.items():
        if s.get(k):
            ENV[env] = s[k]


def add_tool_paths():
    """winget で入れた ffmpeg などは、入れた直後の窓では PATH に入っていない。よくある場所を足す。"""
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    extra = [local / "Microsoft" / "WinGet" / "Links"]
    pk = local / "Microsoft" / "WinGet" / "Packages"
    if pk.is_dir():
        extra += list(pk.glob("Gyan.FFmpeg*/*/bin"))
    extra += [Path(sys.executable).parent / "Scripts"]
    have = ENV.get("PATH", "")
    ENV["PATH"] = os.pathsep.join([str(p) for p in extra if p.is_dir() and str(p) not in have] + [have])
    os.environ["PATH"] = ENV["PATH"]


def ytdlp() -> list[str]:
    """yt-dlp は Python から入れた物を先に使う (「はじめる.bat」が毎回新しくする)。"""
    if importlib.util.find_spec("yt_dlp"):
        return [sys.executable, "-m", "yt_dlp"]
    return ["yt-dlp"]


def opencode_ok() -> bool:
    """この PC で OpenCode が使えるか。"""
    import story
    try:
        story._opencode_exe()
        return True
    except RuntimeError:
        return False


def llm_args() -> list[str]:
    """OpenCode があれば既定のモデル、無ければ Claude API。"""
    if opencode_ok():
        return []
    if ENV.get("ANTHROPIC_API_KEY"):
        return ["--model", CLAUDE_MODEL]
    raise RuntimeError("LLM が使えない。設定に Claude API のキーを入れてください")


def safe_name(s: str, n: int = 60) -> str:
    """ファイル名に使えない文字を外す。"""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s).strip().rstrip(".")
    return s[:n].rstrip() or "切り抜き"

# 権利の確認。全部にチェックが入らないと AmiVoice に送らない
CHECKS = [
    ("clip", "配信者が切り抜きを許している (CC BY など)"),
    ("ai", "配信者・運営が「AI サービスへの入力」を禁じていない"),
    ("game", "ゲーム会社が実況・動画投稿を許している"),
    ("archive", "編集済みの動画ではなく、ライブ配信のアーカイブである"),
]


# ---------------------------------------------------------------------------
# 動画を調べる
# ---------------------------------------------------------------------------

def video_id(url: str) -> str | None:
    """YouTube の URL から動画 ID (11字) を取る。動画の URL でなければ None。"""
    m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([\w-]{11})", url)
    return m.group(1) if m else None


def probe(url: str) -> dict:
    """yt-dlp で動画の情報だけ取る (動画は落とさない)。"""
    r = subprocess.run(ytdlp() + ["-J", "--no-warnings", "--no-playlist", url],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", env=ENV)
    if r.returncode != 0:
        raise ValueError((r.stderr.strip().splitlines() or ["yt-dlp が失敗した"])[-1])
    j = json.loads(r.stdout)
    vid = j["id"]
    d = WORK / vid
    return {
        "id": vid,
        "url": j.get("webpage_url") or url,
        "title": j.get("title", ""),
        "channel": j.get("channel") or j.get("uploader", ""),
        "duration": j.get("duration") or 0,
        "license": j.get("license") or "",
        "live_status": j.get("live_status") or "",
        "has_chat": "live_chat" in (j.get("subtitles") or {}),
        "cached": {
            "recognize": (d / f"{vid}.amivoice.json").exists(),
        },
        "appkey": bool(ENV.get("AMIVOICE_APPKEY")),
        "out": str(OUT_ROOT / safe_name(j.get("title") or vid)),
    }


# ---------------------------------------------------------------------------
# 作業 (1度に1つ。別のスレッドで動かし、画面は /api/job で様子を読む)
# ---------------------------------------------------------------------------

class Job:
    """1度に1つだけ動かす。画面はこれを 1 秒ごとに読みに来る。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"  # idle / running / done / error
        self.steps: list[dict] = []
        self.log: list[str] = []
        self.clips: list[dict] = []
        self.error = ""
        self.info: dict = {}

    def view(self) -> dict:
        """画面に返す今の様子。"""
        with self.lock:
            return {"state": self.state, "steps": self.steps, "log": self.log[-300:],
                    "clips": self.clips, "error": self.error, "info": self.info,
                    "dir": str(OUT_ROOT / safe_name(self.info["title"] or self.info["id"])) if self.info else ""}

    def say(self, line: str):
        with self.lock:
            self.log.append(line.rstrip("\n"))

    def step(self, i: int, status: str, note: str = ""):
        """i 番目の手順の状態を変える (wait / run / done / skip / error)。"""
        with self.lock:
            self.steps[i]["status"] = status
            if note:
                self.steps[i]["note"] = note

    def run(self, cmd: list[str]) -> str:
        """コマンドを動かし、出力を記録に流す。失敗したら止める。"""
        self.say("$ " + " ".join(Path(c).name if c == sys.executable else c for c in cmd))
        p = subprocess.Popen(cmd, cwd=HERE, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace", env=ENV)
        out = []
        for line in p.stdout:
            out.append(line)
            self.say(line)
        if p.wait() != 0:
            raise RuntimeError(f"止まった: {cmd[2] if cmd[0] == sys.executable else cmd[0]} (終了コード {p.returncode})")
        return "".join(out)


JOB = Job()


def pick_args(o: dict) -> list[str]:
    """画面で選んだ物を、kirinuki.py の引数にする。story・refine・build に同じ物を渡す。"""
    a = ["--format", o["format"], "--top", str(o["top"])]
    if o.get("style"):
        a += ["--style", o["style"]]
    return a


def chosen_order(story_path: Path) -> list[dict]:
    """build --clip N の N 番目がどの場面か。build と同じく、選ばれた物を点の高い順に並べる。"""
    plans = json.loads(story_path.read_text(encoding="utf-8")).get("plans", [])
    ch = [p for p in plans if p.get("chosen")]
    ch.sort(key=lambda p: (-p.get("score", 0), -p.get("emo", 0)))
    return ch


def fmt(ms: int) -> str:
    """ms を「1:23:45」の形にする。"""
    s = ms // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def pipeline(info: dict, o: dict):
    """作業の本体 (_pipeline) を動かす。どこで止まっても、画面にエラーを出して終わる。"""
    try:
        _pipeline(info, o)
    except Exception as e:  # noqa: BLE001  どこで止まっても、画面に出して終わる
        with JOB.lock:
            JOB.state, JOB.error = "error", str(e)


def _pipeline(info: dict, o: dict):
    """URL の動画から .aup2 を作るまでの5つの手順。手順ごとに kirinuki.py を別のプロセスで動かす。
    1回目の書き起こし・動画・チャットは、あれば使い回す。LLM の評価は kirinuki.py story が要るかどうか決める。"""
    vid = info["id"]
    d = WORK / vid
    d.mkdir(parents=True, exist_ok=True)
    media = d / f"{vid}.mp4"
    m = str(media)
    story_path = d / f"{vid}.story.json"
    # ゲームの名前はクレジットに入り、LLM が聞き違いを見つける手がかりにもなる
    title = f"{info['title']} ({o['game']})" if o.get("game") else info["title"]
    src = ["--source-title", title, "--source-url", info["url"]]
    names = ["動画とチャットを取る", "AmiVoice で書き起こす", "LLM で場面を選ぶ",
             "単語登録で送り直す", "AviUtl2 のプロジェクトを書き出す"]
    with JOB.lock:
        JOB.steps = [{"name": n, "status": "wait", "note": ""} for n in names]
        JOB.clips = []
    try:
        # 1. 動画とチャット
        JOB.step(0, "run")
        if media.exists():
            JOB.say(f"{media.name} はある。落とし直さない")
        else:
            JOB.run(ytdlp() + ["--no-playlist", "-f", "bv*[ext=mp4][height<=1080]+ba[ext=m4a]/b[ext=mp4]/b",
                     "--merge-output-format", "mp4", "-o", str(media), info["url"]])
        chat = d / f"{vid}.live_chat.json"
        if info.get("has_chat") and not chat.exists():
            JOB.run(ytdlp() + ["--no-playlist", "--skip-download", "--write-subs", "--sub-langs", "live_chat",
                     "-o", str(d / vid), info["url"]])
        JOB.step(0, "done", "チャットあり" if chat.exists() else "チャット無し")

        # 2. AmiVoice (1回目)
        JOB.step(1, "run")
        if (d / f"{vid}.amivoice.json").exists():
            JOB.step(1, "skip", "前回の結果を使う (送らない)")
        else:
            if not ENV.get("AMIVOICE_APPKEY"):
                raise RuntimeError("AmiVoice の APPKEY が無い。設定に入れてください")
            JOB.run(PY + ["kirinuki.py", "recognize", m])
            JOB.step(1, "done", f"約{info['duration'] // 60}分を送った")

        # 3. LLM
        JOB.step(2, "run")
        cmd = PY + ["kirinuki.py", "story", m] + pick_args(o) + src + llm_args()
        JOB.run(cmd)
        JOB.step(2, "done")

        # 4. 単語登録で送り直す。先に送る長さを出してから送る
        JOB.step(3, "run")
        dry = JOB.run(PY + ["kirinuki.py", "refine", m, "--dry-run"] + pick_args(o))
        sec = re.search(r"これから送る: (\d+) 本、合計 (\d+) 秒", dry)
        if sec and sec.group(1) == "0":
            JOB.step(3, "skip", "送り直すセリフは無い (前回の結果を使う)")
        elif ENV.get("AMIVOICE_APPKEY"):
            JOB.run(PY + ["kirinuki.py", "refine", m] + pick_args(o))
            JOB.step(3, "done", f"{sec.group(1)}本、{sec.group(2)}秒を送った" if sec else "")
        else:
            JOB.step(3, "skip", "AmiVoice の APPKEY が無いので送らない")

        # 5. 1本ずつ書き出す。前に作った物は先に消す (本数が減った時に古い物が残らないように)
        JOB.step(4, "run")
        for f in d.glob(f"{vid}_[0-9]*.*"):
            f.unlink()
        out_dir = OUT_ROOT / safe_name(info["title"] or vid)
        if out_dir.is_dir():
            for f in list(out_dir.glob("*.aup2")) + list(out_dir.glob("*概要欄.txt")):
                f.unlink()
        out_dir.mkdir(parents=True, exist_ok=True)
        order = chosen_order(story_path)
        for n, p in enumerate(order, 1):
            exo = d / f"{vid}_{n}.exo"
            JOB.run(PY + ["kirinuki.py", "build", m] + pick_args(o) + ["--clip", str(n), "--out", str(exo)])
            # 使う人が開く物だけを、ドキュメントの方へ写す。動画の場所は .aup2 の中に書いてある
            name = f"{n:02d} {safe_name(p.get('title', ''), 30)}"
            shutil.copyfile(exo.with_suffix(".aup2"), out_dir / f"{name}.aup2")
            desc = exo.with_suffix(".description.txt").read_text(encoding="utf-8")
            (out_dir / f"{name} 概要欄.txt").write_text(desc, encoding="utf-8")
            with JOB.lock:
                JOB.clips.append({"n": n, "title": p.get("title", ""), "concept": p.get("concept", ""),
                                  "score": p.get("score"), "peak": fmt(p["peak"]), "style": p.get("style", ""),
                                  "aup2": str(out_dir / f"{name}.aup2"), "file": f"{name}.aup2",
                                  "description": desc})
        # 点が足りない候補は切り抜きにしないので、頼んだ本数より少ない事がある
        short = "。セリフだけで話が分かる場面は、これだけだった" if len(order) < o["top"] else ""
        JOB.step(4, "done", f"{len(order)}本{short}")
        with JOB.lock:
            JOB.state = "done"
    except Exception as e:  # noqa: BLE001  画面に出して止まる
        with JOB.lock:
            JOB.state = "error"
            JOB.error = str(e)
            for s in JOB.steps:
                if s["status"] == "run":
                    s["status"] = "error"


def start(info: dict, o: dict) -> str | None:
    """作業を別のスレッドで始める。もう動いていれば、その理由を返す。"""
    with JOB.lock:
        if JOB.state == "running":
            return "ほかの作業が動いている"
        JOB.state, JOB.error, JOB.log, JOB.info = "running", "", [], info
    threading.Thread(target=pipeline, args=(info, o), daemon=True).start()
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 端末に毎回出さない
        pass

    def send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        if self.path == "/":
            self.send(200, (HERE / "ui.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/job":
            self.json(JOB.view())
        elif self.path == "/api/health":
            self.json({"items": setup_check.check(ENV, opencode_ok()), "out": str(OUT_ROOT),
                       "set": {k: bool(load_settings().get(k)) for k in KEYS}})
        else:
            self.send(404, b"not found", "text/plain")

    def do_POST(self):
        """何かをする要求。失敗したら {"error": 理由} を返し、画面に出す。"""
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        try:
            if self.path == "/api/probe":
                if not video_id(body.get("url", "")):
                    raise ValueError("YouTube の動画の URL を入れてください")
                self.json(probe(body["url"]))
            elif self.path == "/api/run":
                checks = body.get("checks") or {}
                if not all(checks.get(k) for k, _ in CHECKS):
                    raise ValueError("権利の確認が全部済んでいない")
                o = {"top": max(1, min(20, int(body.get("top", 5)))),
                     "format": "short" if body.get("format") == "short" else "landscape",
                     "style": body.get("style") or "",
                     "game": (body.get("game") or "").strip()}
                err = start(body["info"], o)
                self.json({"ok": not err, "error": err})
            elif self.path == "/api/open":
                # 切り抜きの置き場所を開く。.aup2 は AviUtl2 で開き、フォルダはエクスプローラーで開く。
                # 置き場所の外は開かない
                OUT_ROOT.mkdir(parents=True, exist_ok=True)
                p = Path(body.get("path") or OUT_ROOT).resolve()
                if OUT_ROOT.resolve() not in [p, *p.parents]:
                    raise ValueError("切り抜きの置き場所の外は開けない")
                if p.suffix == ".aup2":
                    exe = shutil.which("aviutl2.exe") or r"C:\Program Files\AviUtl2\aviutl2.exe"
                    if Path(exe).exists():
                        subprocess.Popen([exe, str(p)])
                    else:
                        os.startfile(p)  # type: ignore[attr-defined]
                else:
                    os.startfile(p if p.is_dir() else p.parent)  # type: ignore[attr-defined]
                self.json({"ok": True})
            elif self.path == "/api/settings":
                # 空の欄は「変えない」。キーは画面に返さない
                s = load_settings()
                for k in KEYS:
                    v = (body.get(k) or "").strip()
                    if v:
                        s[k] = v
                SETTINGS.parent.mkdir(parents=True, exist_ok=True)
                SETTINGS.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")
                apply_settings()
                self.json({"ok": True})
            elif self.path == "/api/checks":
                self.json([{"key": k, "label": v} for k, v in CHECKS])
            else:
                self.json({"error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            self.json({"error": str(e)}, 400)


def main():
    """設定を読み、作業の置き場所を用意して、画面のサーバーを立てる。"""
    apply_settings()
    add_tool_paths()
    WORK.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{PORT}"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        # もう開いている時は、その画面を出すだけ
        print("もう動いています。ブラウザの画面を開きます")
        webbrowser.open(url)
        return
    print(f"{url} を開いています。この窓を閉じるとツールが止まります")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    srv.serve_forever()


if __name__ == "__main__":
    main()
