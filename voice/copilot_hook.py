"""VS Code の Copilot Chat のフック(~/.copilot/hooks)から呼ばれ、返答を読み上げる。

SessionStart     : 管理プロセスを起動する(start.py と同じ)
UserPromptSubmit : 読み上げ中なら止め、管理プロセスも確認する
Stop             : 切り離した子(--speak)に読み上げを任せ、すぐ終わる
--speak F        : 内部用。記録ファイル F から最後の返答を取り出して読み上げる

標準出力には何も出さない(Copilot が JSON として解釈する)。終了コードは常に 0。
"""
import json
import subprocess
import sys
import time
from pathlib import Path

from common import log

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
WAIT_SECONDS = 2.0  # 記録の書き出しが遅れているときに待つ上限


def is_vscode(event):
    """~/.copilot/hooks はターミナルの Copilot CLI も読む。VS Code 以外では何もしない。"""
    return "GitHub.copilot-chat" in str(event.get("transcript_path") or "")


def find_reply(path):
    """最後の user.message より後の、ツール呼び出しを伴わない最後の返答。なければ None。
    記録の形式は公式に保証されていないので、読めない行は飛ばす(書きかけの最終行も含む)。"""
    try:
        raw = Path(path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    reply = None
    # splitlines() は U+2028 / U+2029 / U+0085 でも切る。JSON.stringify はこれらをエスケープしないので、\n だけで分ける
    for line in raw.split("\n"):
        try:
            entry = json.loads(line)
            kind, data = entry["type"], entry.get("data")
        except (ValueError, KeyError, TypeError):
            continue
        if kind == "user.message":
            reply = None  # これより前の返答は古い
        elif kind == "assistant.message" and isinstance(data, dict):
            content = data.get("content")
            # content があってもツール呼び出しの前置きは、最終の返答ではない
            if isinstance(content, str) and content.strip() and not data.get("toolRequests"):
                reply = content
    return reply


def wait_reply(path):
    deadline = time.time() + WAIT_SECONDS
    while True:
        reply = find_reply(path)
        if reply or time.time() >= deadline:
            return reply
        time.sleep(0.25)


def run_speak(path):
    from common import load_config, speak_paused
    import speak  # 重い import(numpy など)は speak() の中なので、ここでは軽い

    cfg = load_config()
    if not cfg["speak"] or speak_paused():  # 声で止めている間は、返答の記録を待たずに終わる
        return
    reply = wait_reply(path)
    if reply is None:
        log("copilot_hook.py: 読み上げる返答が記録に見つかりませんでした")
        return
    text = speak.to_speech(reply, speak.load_readings())
    if text:
        speak.speak(text, cfg)


def child_argv(transcript):
    exe = Path(sys.executable).with_name("pythonw.exe")
    return [str(exe), str(Path(__file__).resolve()), "--speak", transcript]


def spawn_detached(argv):
    """フックの終了を待つ Copilot は、標準入出力のパイプが閉じるまで待つ。子には継承させない。"""
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):  # ジョブから抜けられない環境ではそのまま
        try:
            subprocess.Popen(argv, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            continue
    log("copilot_hook.py: 読み上げの子プロセスを起動できませんでした")


def ensure_manager():
    from start import launch_manager, mutex_exists, settings

    if not mutex_exists(settings(None)["mutex"]):
        launch_manager(None)


def stop_speaking():
    import speak

    speak.CURRENT.write_text("")


def copilot_session(event):
    """セッションの区別。イベントに ID があればそれ、なければ記録ファイルのパス(セッションごとに別ファイルのはず)。"""
    import speak

    return speak.event_session(event) or str(event.get("transcript_path") or "")


def hook():
    event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if not is_vscode(event):
        return
    name = event.get("hook_event_name")
    if name == "SessionStart":
        ensure_manager()
    elif name == "UserPromptSubmit":
        stop_speaking()
        try:
            import speak
            speak.record_turn(event, copilot_session(event), "copilot")
        except Exception as e:
            log(f"copilot_hook.py エラー(声か文字かの判定): {e!r}")
        ensure_manager()
    elif name == "Stop":
        try:
            from common import load_config
            import speak
            if speak.skip_typed(load_config(), copilot_session(event)):
                return
        except Exception as e:
            log(f"copilot_hook.py エラー(声か文字かの判定): {e!r}")
        spawn_detached(child_argv(event["transcript_path"]))


def main():
    try:
        if len(sys.argv) > 2 and sys.argv[1] == "--speak":
            run_speak(sys.argv[2])
        else:
            hook()
    except Exception as e:
        log(f"copilot_hook.py エラー: {e!r}")


if __name__ == "__main__":
    main()
