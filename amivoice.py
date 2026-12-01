"""AmiVoice API の非同期 HTTP インターフェースに音声を送り、結果の JSON を受け取る。

API キーは環境変数 AMIVOICE_APPKEY から読む。コードやファイルには書かない。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

BASE = {
    "v1": "https://acp-api-async.amivoice.com/v1/recognitions",
    "v2": "https://acp-api-async.amivoice.com/v2/recognitions",
}


def _appkey() -> str:
    """APPKEY を環境変数から読む。画面から入れた物は、app.py がこの環境変数にして渡す。"""
    key = os.environ.get("AMIVOICE_APPKEY")
    if not key:
        sys.exit("環境変数 AMIVOICE_APPKEY に API キーを入れてください")
    return key


def extract_audio(media: Path, out_dir: Path) -> Path:
    """動画から 16kHz モノラル 16bit の WAV を取り出す。API は FLAC を受け付けない。"""
    out = out_dir / (media.stem + ".wav")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(media),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)],
        check=True,
    )
    return out


def submit(audio: Path, api: str = "v1", engine: str = "-a-general",
           diarization: bool = False, words: list[dict] | None = None) -> str:
    """音声を送ってジョブを登録し、sessionid を返す。結果は wait で受け取る (非同期 HTTP API)。

    送る設定:
      sentimentAnalysis=True  感情の値も返させる (このツールの山探しの元)
      loggingOptOut=True      送った音声をサービスの改善に使わせない
      profileWords            単語登録。refine の時だけ、LLM が挙げた聞き違いの語を渡す"""
    opts = [f"grammarFileNames={engine}", "sentimentAnalysis=True", "loggingOptOut=True"]
    if words:
        # 単語登録 (profileWords)。「表記 読み」を | でつなぎ、値は URL エンコードする
        from urllib.parse import quote
        opts.append("profileWords=" + quote("|".join(f"{w['written']} {w['reading']}" for w in words)))
    if diarization:
        opts.append("speakerDiarization=True")
    with audio.open("rb") as f:
        r = requests.post(
            BASE[api],
            headers={"Authorization": f"Bearer {_appkey()}"},
            data={"d": " ".join(opts)},
            files={"a": (audio.name, f)},
            timeout=600,
        )
    r.raise_for_status()
    body = r.json()
    if "sessionid" not in body:
        raise RuntimeError(f"ジョブを登録できない: {body.get('code')} {body.get('message')}")
    return body["sessionid"]


def wait(session_id: str, api: str = "v1", interval: float = 10.0) -> dict:
    """ジョブが終わるまで interval 秒ごとに状態を聞き、終わったら結果の JSON を返す。"""
    url = f"{BASE[api]}/{session_id}"
    while True:
        r = requests.get(url, headers={"Authorization": f"Bearer {_appkey()}"}, timeout=60)
        r.raise_for_status()
        body = r.json()
        status = body.get("status")
        print(f"  {time.strftime('%H:%M:%S')} {status}", flush=True)
        if status == "completed":
            return body
        if status == "error":
            raise RuntimeError(f"認識に失敗: {body.get('error_message')}")
        time.sleep(interval)


def cut_audio(media: Path, start_ms: int, end_ms: int, out: Path) -> Path:
    """セリフ1本分を切り出す。-ss を -i の後に置き、ミリ秒単位で正確に切る。"""
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(media),
         "-ss", f"{start_ms / 1000:.3f}", "-to", f"{end_ms / 1000:.3f}",
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)],
        check=True,
    )
    return out


def recognize_audio(audio: Path, api: str = "v1", engine: str = "-a-general",
                    words: list[dict] | None = None) -> dict:
    """切り出した音声1本を送り、結果を待って返す。refine で使う。"""
    sid = submit(audio, api=api, engine=engine, words=words)
    return wait(sid, api=api)


def recognize(media: Path, out_json: Path, api: str = "v1", engine: str = "-a-general",
              diarization: bool = False) -> dict:
    """配信を丸ごと送り、結果を out_json に保存する (recognize の1回目)。配信の長さと同じだけ利用枠を使う。"""
    with tempfile.TemporaryDirectory() as td:
        audio = extract_audio(media, Path(td))
        print(f"送信: {audio.name} ({audio.stat().st_size / 1e6:.1f} MB) → {api}")
        sid = submit(audio, api=api, engine=engine, diarization=diarization)
    print(f"sessionid={sid}")
    result = wait(sid, api=api)
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result
