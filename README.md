# ThreadClipperX

Xの投稿を、ブラウザもログインもAPIキーもなしに読むための道具です。投稿単体から、作者のスレッド全体、返信、引用、長文（ノート）とX Articleの全文までを、公開情報だけから組み立てます。

画像と動画は保存しません。核は汎用のPythonスクリプトで、スキル／コネクタの包み紙と運用規則は作者（MeiMei）とそのMuse用です。文章化そのものは読む側のAIが行い、この道具はコンタクトシートと字幕テキストを渡します。`--media` を付けた時だけ、写真と動画のコンタクトシートを非公開の一時セッションへ切り取り、読み終わったら `--cleanup` で破棄を確認します。動画ファイルと個別フレームは、コンタクトシートを作った直後にこの道具自身が削除します。残すのはテキスト記録だけです。

## 使い方

```text
python3 bin/threadclipperx.py "<X status URL>" --media
python3 bin/threadclipperx.py --cleanup /tmp/threadclipperx-...
```

- `--media-accuracy 1|2|3`：動画フレームの間隔の目安（5秒/2秒/1秒、最大12/20/30フレーム。長尺は上限内で均等割り、1秒以上の動画は最低6フレーム）と大きさ、写真のサイズ（small/medium/large）に連動します。コンタクトシートは1枚最大12フレームで分割します
- 字幕：動画のHLS配信リストに字幕トラックがあれば、時刻付きテキストとして出力します（自動生成字幕はその旨を明記。誤変換があり得ます）。字幕ファイルは保存しません。字幕はフレーム抽出より先に取るので、画像側が失敗しても字幕テキストは出ます。取得失敗と字幕なしは区別して表示します
- `--json`：構造化出力。一時セッションと破棄要否も含みます
- `--mode post`：投稿1件だけを速く読む。長文は途中で切れる可能性があります

## 設計

- ログイン、Cookie、APIキーを使わない
- 取得先はXの公開syndication、公開ページ、`pbs.twimg.com`、`video.twimg.com` に固定
- 直結ネットワークモードを持たない。分岐コードも存在しない
- 読めなかった時にブラウザへ fallback しない。失敗と理由を返して止まる
- 画像・動画・フレームを保管しない。Xのコンテンツは消費し、テキスト記録と投稿IDだけを残す
- 音声は推測で文字起こししない。Xの字幕トラックがあれば拾い、無ければ未文字起こしと明記する。音声認識モデルは入れない
- 応答サイズに上限があり、投稿側の失敗（Exit code 3）と経路側の失敗（Exit code 4）を区別する
- 印付きの古い一時セッション（1時間以上）は起動時に自動削除する
- 一括収集やポーリングには使わない

動画取得には `ffmpeg` と Pillow が必要です（欠けている場合はどちらが無いか表示します）。テキスト取得だけならPython標準ライブラリで動きます。オフラインテストは `python3 -m unittest discover -s tests` で実行できます。

## 出自とライセンス

ThreadClipperXは、nyanshiba/muse-tan の `x_thread`（MIT）を監査し、危険な部分を切り取り、画像・動画を残さない設計と動画のテキスト化を追加した派生です。MeiMeiとMuseが一緒に作りました（developed with Muse）。原典の著作権表示とMITライセンスは [LICENSE](LICENSE) に残しています。

syndicationエンドポイントはXの非公式・未文書化のもので、予告なく変更・廃止される可能性があります。


## Optional local speech recognition

No ASR model is bundled. If you have a local speech-recognition tool
(for example whisper.cpp or a Japanese model of your choice), pass it
with `--asr-command '<cmd>'`. For videos without an X caption track,
the helper extracts temporary 16 kHz mono audio, runs your command
with the WAV path as its last argument (or in place of a literal
`{audio}` token), and prints its stdout as a transcript labelled
"local ASR command (may contain errors)". The audio file is deleted
afterwards. The command is chosen by the operator only; it is never
taken from post content.
