# kirinuki

配信のアーカイブから、縦長の切り抜きショートの下書きを作るツールです。
書き出すのは、動画編集ソフト AviUtl2 のプロジェクトの .aup2 です。人が AviUtl2 で開いて仕上げ、動画に書き出します。

盛り上がった所は、音量ではなく AmiVoice API の感情分析の値で探します。
感情が普段より跳ねた所を候補にし、LLM がセリフを読んで、話が分かる場面と範囲とタイトルを決めます。
字幕と字幕の動き・チャットのコメントカード・叫び声の音量の調整までを付けて書き出します。

## 流れ

```mermaid
flowchart TB
  url["配信の URL"] --> dl["yt-dlp<br>動画とチャットのリプレイ"]
  dl --> rec["1. recognize<br>配信を丸ごと送る"]
  rec <--> ami[("AmiVoice API<br>書き起こし + 感情の値")]
  rec --> peak["山の候補<br>感情の値が普段より跳ねた所"]
  peak --> story["2. story<br>範囲・タイトル・見た目の型を決める"]
  story <--> llm[("LLM<br>OpenCode Go")]
  story --> refine["3. refine<br>選んだ場面のセリフだけ送り直す"]
  refine <--> ami2[("AmiVoice API<br>単語登録付き")]
  refine --> build["4. build<br>字幕・コメントカード・音量・無言を詰める"]
  dl -. チャット .-> build
  build --> aup2["切り抜きの .aup2<br>最大20本"]
  aup2 --> human["人が選んで AviUtl2 で仕上げる"]
```

## 要る物

- Windows
- AmiVoice API の APPKEY。非同期 HTTP API の v2 に、感情分析を付けて送る
- LLM。OpenCode が入っていれば OpenCode Go の DeepSeek V4.1 Flash を使う。無ければ Claude API のキーを入れる
- AviUtl2。書き出したプロジェクトを開いて仕上げるのに使う

Python・ffmpeg・yt-dlp は、無ければ `はじめる.bat` が入れます。

## 使う前に確かめる事

このツールは、配信の音声を AmiVoice に、書き起こしを LLM に送ります。素材にする配信は、次の4つを確かめてから使ってください。

1. 配信者が切り抜きを許しているか。クリエイティブ・コモンズ 表示、つまり CC BY の配信なら許されている
2. 配信者や運営が「AI サービスへの入力」を禁じていないか
3. ゲーム会社が実況・動画投稿を許しているか。CC BY は配信者の権利にしか及ばない
4. 編集済みの動画ではなく、ライブ配信のアーカイブか

画面では、この4つにチェックを入れるまで「作る」を押せません。

AmiVoice の利用枠は、送った音声の長さだけ使います。2時間の配信なら、1回目に2時間分を送ります。
送る時は `loggingOptOut=True` を付けているので、送った音声と認識結果はサーバーに保存されません。

## 画面から動かす

1. `はじめる.bat` をダブルクリックする。足りない物を入れてから、ブラウザに画面が開く
2. 最初に開いた時は「準備」に足りない物が出る。AmiVoice の APPKEY と LLM のキーは、画面の「設定」に入れる
3. 配信の URL を入れて「調べる」を押す。タイトル・長さ・ライセンス・ライブのアーカイブかどうかが出る
4. 確認の4項目にチェックを入れ、ゲームの名前と本数を選んで「作る」を押す
5. できた切り抜きの「AviUtl2 で開く」を押して、仕上げる

キーは、自分の PC の `%APPDATA%\kirinuki\settings.json` にだけ保存します。

見た目の型が使うフォントが入っていない時は、「準備」に配布ページへのリンクが出ます。フォントの使用条件は [フォントの使用条件.md](フォントの使用条件.md) にまとめました。
字幕の動きのスクリプト `aviutl2/@kirinuki.tra2` は、AviUtl2 のスクリプトの場所へ自動で写します。

## できる物

- `ドキュメント\切り抜き\<配信のタイトル>\01 タイトル.aup2`。番号は LLM の点の高い順
- 同じ名前の `概要欄.txt`。元配信のタイトルと URL を書いた概要欄の下書き

途中のファイルは `%LOCALAPPDATA%\kirinuki\work\<動画ID>\` に残ります。同じ配信を2回目に使う時は、AmiVoice に丸ごと送り直しません。

## コマンドで動かす

画面は、次のコマンドを順に呼んでいます。

```powershell
$env:AMIVOICE_APPKEY = "..."   # APPKEY はファイルに書かない
$m = "$env:LOCALAPPDATA\kirinuki\work\<動画ID>\<動画ID>.mp4"
python kirinuki.py recognize $m
python kirinuki.py story $m --format short --top 5 --source-title "<配信のタイトル> (<ゲームの名前>)" --source-url <配信の URL>
python kirinuki.py refine $m --format short --top 5 --dry-run
python kirinuki.py refine $m --format short --top 5
python kirinuki.py build $m --format short --top 5 --clip 1 --out ($m -replace '\.mp4$', '_1.exo')
```

1. recognize: 配信の音声を丸ごと AmiVoice に送り、書き起こしと感情の値を取る
2. story: 感情の山を候補にして LLM に評価させ、切り抜く場面を決める
3. refine: 選んだ場面のセリフだけを、単語登録を付けて送り直す。`--dry-run` で、送る長さを先に出せる
4. build: 何本目かを `--clip` で選び、.aup2 を書き出す

コードの読み方は [コードの読み方.md](コードの読み方.md) に書きました。

## ライセンス

コードは MIT ライセンスです。[LICENSE](LICENSE) を見てください。
見た目の型が使うフォントは同梱していません。フォントの条件は [フォントの使用条件.md](フォントの使用条件.md) にあります。
