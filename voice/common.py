"""listen.py と speak.py の共通部分。"""
import ctypes
import json
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEYS = {"right ctrl": 0xA3, "right shift": 0xA1, "right alt": 0xA5,
        "pause": 0x13, "scroll lock": 0x91, "f13": 0x7C}

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetAsyncKeyState.restype = ctypes.c_short


def entrypoint_ok():
    """全プロジェクトのフックから呼ばれる。VS Code 以外(ターミナルの CLI や自動実行)では何もしない。"""
    entry = os.environ.get("CLAUDE_CODE_ENTRYPOINT")
    return not entry or entry == "claude-vscode"


def load_config():
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8-sig"))
    # 声のIDを claude から default に変えた。旧い設定の値はここで読み替える(読み上げ・設定画面・返事の声は、すべてここを通る)
    if isinstance(cfg, dict) and cfg.get("voice") == "claude":
        cfg["voice"] = "default"
    return cfg


PLAYING = HERE / ".playing"  # 読み上げ中は speak.py が更新し続ける


def is_playing():
    """読み上げの声をマイクが拾ってウェイクワードと誤認しないための判定。"""
    try:
        return time.time() - PLAYING.stat().st_mtime < 0.7
    except OSError:
        return False


SPEAK_PAUSE = HERE / ".speakpause"  # 声で読み上げを止めている間だけある。中身は「いつまで」(epoch 秒。解除するまでは inf)
DEFAULT_PAUSE_MINUTES = 30


def pause_minutes(cfg):
    """止めてから自動で戻るまでの分。0 なら自動では戻らない。項目がない・値が不正なら既定。"""
    v = cfg.get("speakPauseMinutes", DEFAULT_PAUSE_MINUTES)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1440:
        return DEFAULT_PAUSE_MINUTES
    return v


def pause_until():
    """読み上げを止めている期限(epoch 秒。解除するまでは inf)。止めていない・期限切れなら 0。
    設定の speak は書き換えず、この状態だけで止めるので、再起動しても効き、期限が来れば自然に戻る。"""
    try:
        until = float(SPEAK_PAUSE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0.0
    if until > time.time():
        return until
    SPEAK_PAUSE.unlink(missing_ok=True)
    return 0.0


def speak_paused():
    return pause_until() > 0


def set_pause(minutes):
    """読み上げを止める。minutes が 0 なら解除するまで。戻り値は期限。"""
    until = time.time() + minutes * 60 if minutes else float("inf")
    tmp = SPEAK_PAUSE.with_name(SPEAK_PAUSE.name + ".tmp")
    tmp.write_text(repr(until), encoding="utf-8")
    os.replace(tmp, SPEAK_PAUSE)
    return until


def clear_pause():
    SPEAK_PAUSE.unlink(missing_ok=True)


def is_down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def log(message):
    with open(HERE / "voice.log", "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
