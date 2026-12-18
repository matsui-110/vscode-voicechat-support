# vscalude-voice(VS Code の Claude Code を、声で使う)

VS Code の Claude Code に声で話しかけ、返答を読み上げてもらうための仕組みです。音声認識も読み上げも自分の PC の中で処理するので、音声は外部に送られません(モデルなどのダウンロードを除く)。

**入れ方と使い方は、同じ zip に入っている「導入と使い方ガイド.pdf」を見てください。**

このファイルには、ガイドに載せていない補足(インストーラーが変える設定、設定ファイルの項目、ライセンス)をまとめています。

## すぐに始める

1. zip を右クリックして「すべて展開」します(警告が多いときは、展開する前に zip の「プロパティ」で「許可する」にチェックを入れます)。
2. `install.cmd` をダブルクリックします。「Windows によって PC が保護されました」と出たら、「詳細情報」→「実行」と押します。
3. 終わったら、VS Code で Claude Code のパネルを開きます。約30秒で読み上げも使えるようになります。
4. 「クロード君、〇〇して」と話しかけるか、右 Ctrl を押している間に話します。

展開したフォルダの `_files` の中は、インストーラーの部品なので触らないでください。

必要なもの: Windows 10 / 11(64ビット)、VS Code と Claude Code の拡張機能、マイク、空き容量約 12GB(読み上げなしなら約 3GB)。読み上げには NVIDIA の GPU(メモリ 8GB 以上を推奨)が要ります。GPU がない PC では、音声入力だけが入ります。Python や管理者権限は要りません。

## インストーラーが変えるもの

- 導入先は `%LOCALAPPDATA%\vscalude-voice` です。変えるときは `install.cmd -InstallDir D:\voice` のように実行します。読み上げを入れないときは `install.cmd -NoTts` を付けます。
- スタートメニューに「音声チャットの設定」(設定画面)を作ります。作れなかったときは警告だけ出して、導入は続けます。
- 次の3つのユーザー設定に追記します。変更前に、同じ場所に日時付きのバックアップを作ります。
    - `%USERPROFILE%\.claude\settings.json`: 音声チャットを起動し、返答を読み上げるための「フック」。ほかの設定には触れません。別の場所の vscalude-voice を指すフックがあるときは、二重に読み上げないよう置き換えます。
    - `%USERPROFILE%\.copilot\hooks\vscalude-voice.json`: Copilot Chat 用のフック。Copilot Chat を使わなくても害はありません。
    - `%APPDATA%\Code\User\keybindings.json`: Ctrl+Alt+Shift+F12 と F11 の割り当て(Claude Code と Copilot Chat のチャット欄へカーソルを移すため)。すでに別の割り当てがあるキーには触りません。
- 途中で失敗したら、もう一度 `install.cmd` を実行すると続きから進みます。インストーラー一式は導入先の `setup\` に残ります。

## 設定ファイル(補足)

ふだんは設定画面で変えます。画面にない項目は、導入先の `voice\config.json` を編集して保存します。JSON が壊れている間は反映されません。

| 項目 | 内容 |
|---|---|
| `speak` | `false` で読み上げを止める |
| `speakProgress` | `true` で、作業の途中に書くメッセージも読み上げる(初期値は `false`) |
| `voice` | 声のID |
| `volume` | 読み上げの音量(0〜1、初期値 0.3) |
| `speed` | 読み上げの速さ(0.7〜2.0、初期値 1.8) |
| `maxChars` | 読み上げる文字数の目安。超えた分は省略する |
| `speakPauseMinutes` | 声で「読み上げ止めて」と言ったあと、自動で戻るまでの分(初期値 30)。0 なら「読み上げ再開」と言うまで戻らない |
| `wakeName` / `copilotWakeName` | 呼びかけの名前。直接書き換えるときは `wakeWords` / `copilotWakeWords` と `wakePrompt` も合わせる |
| `wakeHeard` / `copilotWakeHeard` | 声で登録した聞こえ方。名前を変えると空になる |
| `wakeReply` | 名前だけ呼んだときの返事(初期値「はい、なんでしょう。」)。空にすると「ピッ」という音になる |
| `copilotWake` | `false` で、Copilot 宛ての呼びかけだけを止める |
| `wakeWord` | `false` で呼びかけを無効にし、マイクを常時は使わない |
| `pushToTalkKey` | 押して話すキー。`right ctrl` `right shift` `right alt` `pause` `scroll lock` `f13` |
| `autoSend` | `false` で、送信前に自分で確認できる |
| `sttThreads` | 音声認識に使う CPU スレッド数。重いと感じたら減らす |

読み方の辞書は2つのファイルです。`voice\readings-default.json` は標準の辞書で、更新のたびに上書きされます。`voice\readings.json` は自分用の辞書で、標準より優先され、更新しても上書きされません(`{ "Kubernetes": "クーバネティス", "Docker": "" }` のように書き、読みを空にすると標準のその項目を使いません)。

声を足すときは、声の見本にする数秒〜十数秒の音声ファイルを、導入先の `tts-server\voices\` に置きます。ファイル名(半角の英数字と `_` `-`)が声のIDになり、設定画面を開き直すと一覧に出ます。

## ログ

導入先の `voice\` に残ります。困ったときは、これを詳しい人に見せてください。

- `listen.log`: 音声入力の記録。**聞き取った文がそのまま入ります。** 渡す前に中身を確かめてください。
- `tts-server.log`: 読み上げサーバーの記録。
- `voice.log`: エラーの記録。

## 消し方

導入先(または展開した zip)の `uninstall.cmd` をダブルクリックします。音声チャットを止め、インストーラーが足したフック・キー割り当て・スタートメニューの項目を消して、導入先を削除します。導入先を指定して入れたときは `uninstall.cmd -InstallDir D:\voice` のようにします。

## ライセンスと出典

インストール時にダウンロードして使うものです。

| 名前 | 用途 | ライセンスなど |
|---|---|---|
| Parakeet(`parakeet-tdt_ctc-0.6b-ja`、NVIDIA。sherpa-onnx 用に変換したもの) | 音声認識 | CC-BY-4.0。帰属表示が必要です: 「NVIDIA parakeet-tdt_ctc-0.6b-ja(CC-BY-4.0)を、k2-fsa/sherpa-onnx の ONNX 版で利用」 |
| Irodori-TTS-Server(Aratako) | 読み上げサーバー | MIT |
| Irodori-TTS v5(Aratako、量子化版) | 読み上げのモデル | MIT。ただし、モデルカードに、なりすましや誤情報を目的とした利用を禁じる倫理的な制限があります。守って使ってください |
| Semantic-DACVAE-Japanese-32dim(Aratako) | 音声の符号化 | MIT |
| silentcipher(Sony) | 音声の透かし(読み上げサーバーが使う) | コード(GitHub の SesameAILabs/silentcipher、Sony Research)は MIT。モデル(Hugging Face の sony/silentcipher)のライセンスは、モデルカードにも HF のメタデータにも記載が見つかりませんでした(未確認) |
| uv(Astral) | 導入先の Python と環境の管理 | MIT または Apache-2.0 |
| MinGit(Git for Windows) | git がない PC だけ。導入先に置きます | GPL-2.0 など |
| faster-whisper(の VAD)、sherpa-onnx、sounddevice、NumPy など | 音声入力 | それぞれの配布元のライセンス |
| PyTorch など | 読み上げの実行 | それぞれの配布元のライセンス |

同梱の声の見本(`tts-server\voices\claude_*.wav` と `female_*.wav`)は、合成音声です。
