# vscalude-voice

VS Code の Claude Code(と Copilot Chat)に声で話しかけ、返答を読み上げてもらうための仕組み。音声認識も読み上げも PC の中で処理するので、音声は外部に送らず、追加のトークンも使わない。

対象は Windows 10 / 11(64ビット)。読み上げには NVIDIA の GPU(メモリ 8GB 以上を推奨)が要る。GPU がない PC では音声入力だけを使う。

## できること

- **声で入力する:** 「クロード君、〇〇して」と呼びかけるか、右 Ctrl を押している間に話す。文字にしてチャット欄に貼り付け、自動で送信する。「コパイロット君、〇〇して」なら Copilot Chat に送る。
- **返答を読み上げる:** Claude Code と Copilot Chat の返答を読む。コード、表、URL、絵文字は読まない。右 Ctrl を軽く押すと止まる。
- **声で読み上げを止める・戻す:** 「クロード君、読み上げ止めて」「読み上げ再開」。止めたままでも、30分(設定で変更可)たつと自動で戻る。
- **設定画面:** ブラウザで声、速さ、音量、呼びかけの名前、読み方の辞書を変え、その場で試聴できる。
- **配布:** 小さな zip を配り、受け取った人は `install.cmd` を実行するだけで使える。Python や管理者権限は要らない。

## 仕組み

1. Claude Code のパネルを開くと、ユーザー設定のフックが `voice/start.py` を呼ぶ。常駐の管理プロセスが1つだけ立ち上がり、「音声入力」と「読み上げサーバー」を起動する(読み上げが使えるまで約30秒)。
2. **音声入力**(`voice/listen.py`): VS Code が前面にある間だけマイクを開き、話し声を Parakeet(CPU、約0.3秒)で文字にする。呼びかけの判定は `voice/wake.py` が行う。入力の前に、キー割り当て(Ctrl+Alt+Shift+F12)でカーソルをチャット欄へ移し、クリップボード経由で貼り付ける。
3. **読み上げ**(`voice/speak.py`): 返答の完了時のフックで呼ばれ、文章を読みやすく整え(辞書、英字のカタカナ化)、ローカルの Irodori-TTS v5 サーバー(`127.0.0.1:8088`)で合成して再生する。

| 使っているもの | 内容 |
|---|---|
| 音声認識 | Parakeet(日本語、int8 量子化、約625MB)。CPU で動かす |
| 読み上げ | Irodori-TTS-Server(MIT)と Irodori-TTS-v5-Small-Quantized。GPU で動かす |
| 実行環境 | Python 3.12 と uv。インストーラーが導入先に閉じて入れる |

## フォルダ

| パス | 内容 |
|---|---|
| `voice/` | 本体(音声入力、読み上げ、起動管理、設定画面、辞書) |
| `installer/` | 配布用 zip を作る `build.ps1` とインストーラー一式、利用者向けの README とガイド PDF |
| `docs/voice-chat.md` | 詳しい説明(設定項目、設計の理由、測定結果、変更の記録、未確認のこと) |
| `tts-server/` | 読み上げサーバー(git 管理外。インストーラーが取得する) |
| `voice/models/` | 音声認識モデル(git 管理外) |

## 使い始める

利用者として入れるときは、`installer/build.ps1` で作った zip を展開し、`install.cmd` を実行する。手順は zip に入っている「導入と使い方ガイド.pdf」、補足は [installer/README.md](installer/README.md) にある。

```powershell
powershell -File installer\build.ps1 -Version 0.0.1   # dist\vscalude-voice-0.0.1.zip ができる
```

管理プロセスを止めるときは、`voice/start.py --stop` を実行する。

## 設定

設定画面(スタートメニューの「音声チャットの設定」)か、`voice/config.json` の直接編集で変える。保存すれば反映される。配布の初期値は `installer/config.default.json`。項目の一覧は [docs/voice-chat.md](docs/voice-chat.md#設定voiceconfigjson) を参照。

## 注意

- `voice/listen.log` には、聞き取った文がそのまま入る。人に渡す前に中身を確かめる。
- 実際の人の声での認識精度と、マイク経由での呼びかけの精度は、まだ十分に測っていない(測定は主に合成音声で行った)。
- WSL のフォルダで使うには、WSL 側にもフックが要る。SSH の接続先では使えない。
