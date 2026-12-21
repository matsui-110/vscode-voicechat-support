"""設定画面。ブラウザで声・速さ・音量・辞書などを変える。

.venv\\Scripts\\pythonw.exe voice\\settings_app.py で起動し、既定のブラウザを開く。
画面が閉じられると、約5秒で自分から終わる。
引数(試験用): --no-browser  ブラウザを開かない / --url-file F  開く URL を F に書く
"""
import io
import json
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import traceback
import wave
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import speak
import wake
from common import HERE, KEYS, load_config, log

ROOT = HERE.parent
VOICES_DIR = ROOT / "tts-server" / "voices"
SERVER_PY = ROOT / "tts-server" / "server" / ".venv" / "Scripts" / "python.exe"
CONFIG = HERE / "config.json"
HTML = HERE / "settings.html"

TOKEN_HEADER = "X-Settings-Token"
MAX_BODY = 1024 * 1024
PREVIEW_MAX = 200
VOICE_EXTS = {".wav", ".flac", ".mp3", ".m4a", ".ogg", ".opus", ".aac", ".webm"}
VOICE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
VOICE_LABELS = {
    "default": "標準の声",
    "female_standard": "低めの女性・標準",
    "female_mature": "深みのある大人の女性",
    "female_announcer": "アナウンサー風",
    "female_soft": "やわらかい声",
}
# サーバーが [ ] < > を話し方のタグと解釈するため、読みには使わせない
BAD_READING = re.compile(r"[\[\]<>\uff3b\uff3d\uff1c\uff1e\r\n]")
EDITABLE = ("speak", "speakProgress", "speakTyped", "voice", "speed", "volume", "numSteps", "ttsHighPerformance", "maxChars", "speakPauseMinutes", "pushToTalkKey", "autoSend", "wakeWord", "wakeReply") + wake.WAKE_KEYS
LISTEN_WAIT = 8       # 声で登録: 話し始めるまで待つ秒数
LISTEN_STALL = 3      # マイクから音が届かないまま、これだけ待ったら止める

# 画面が生きている間は動く。終了の判定(秒)
START_WAIT = 60       # 起動後、最初の接続を待つ
GRACE = 5             # 開いている画面が0になってから終わるまで
STALE = 150           # 知らせが途絶えたら閉じたとみなす(裏のタブはタイマーが1分に1回まで遅くなる)
GAP_LIMIT = 10        # 監視の間隔がこれより空いたらスリープ復帰とみなす

write_lock = threading.Lock()
preview_lock = threading.Lock()
prepare_lock = threading.Lock()   # 声で登録: モデルの読み込みは1回だけ
listen_lock = threading.Lock()    # 声で登録: マイクは同時に1件だけ


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


# ---------------- 設定ファイル ----------------

def read_text_keep(path):
    """BOM と改行を変えずに読む。戻り値は (本文, BOM があったか)。"""
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    return raw[3:].decode("utf-8") if bom else raw.decode("utf-8"), bom


def atomic_write(path, text, bom):
    """同じフォルダの一時ファイルに書いて置き換える。置き換えを一時的に拒まれたら短く再試行。"""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    data = text.encode("utf-8")
    tmp.write_bytes(b"\xef\xbb\xbf" + data if bom else data)
    try:
        for i in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 19:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def scan_members(text):
    """最上位のオブジェクトの項目を {名前: (値の始め, 値の終わり)} で返す。他の書式には触れない。"""
    i, n = 0, len(text)

    def ws(i):
        while i < n and text[i] in " \t\r\n":
            i += 1
        return i

    def string_end(i):  # text[i] == '"'
        i += 1
        while i < n and text[i] != '"':
            i += 2 if text[i] == "\\" else 1
        return i + 1

    def value_end(i):
        c = text[i]
        if c == '"':
            return string_end(i)
        if c in "{[":
            depth = 0
            while i < n:
                if text[i] == '"':
                    i = string_end(i)
                    continue
                if text[i] in "{[":
                    depth += 1
                elif text[i] in "}]":
                    depth -= 1
                    if depth == 0:
                        return i + 1
                i += 1
            raise ValueError("閉じていません")
        while i < n and text[i] not in ",}] \t\r\n":
            i += 1
        return i

    i = ws(i)
    if i >= n or text[i] != "{":
        raise ValueError("オブジェクトではありません")
    i = ws(i + 1)
    members = {}
    while i < n and text[i] != "}":
        if text[i] != '"':
            raise ValueError("項目名がありません")
        end = string_end(i)
        key = json.loads(text[i:end])
        i = ws(end)
        if text[i] != ":":
            raise ValueError("':' がありません")
        i = ws(i + 1)
        vend = value_end(i)
        members[key] = (i, vend)
        i = ws(vend)
        if i < n and text[i] == ",":
            i = ws(i + 1)
    return members


def patch_config_text(text, updates):
    """対象の値だけを置き換える。項目がなければ最後に足す。"""
    eol = "\r\n" if "\r\n" in text else "\n"
    for key, val in updates.items():
        members = scan_members(text)
        dumped = json.dumps(val, ensure_ascii=False)
        if key in members:
            a, b = members[key]
            text = text[:a] + dumped + text[b:]
            continue
        close = text.rindex("}")
        head = text[:close].rstrip()
        m = re.search(r'^([ \t]+)"', text, re.M)
        indent = m.group(1) if m else "  "
        sep = "" if head.endswith("{") else ","
        text = f'{head}{sep}{eol}{indent}"{key}": {dumped}{eol}{text[close:]}'
    return text


def load_cfg_safe():
    try:
        cfg = load_config()
        if not isinstance(cfg, dict):
            raise ValueError("オブジェクトではありません")
        return cfg, None
    except Exception as e:
        return None, f"config.json を読めません({e})。直すまで、設定は保存できません。"


def voice_list():
    """voices/ を直接読んで作る。サーバーが止まっていても出る。"""
    aliases, hidden = [], set()
    try:
        data = json.loads((VOICES_DIR / "voices.json").read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            for vid, spec in data.items():
                aliases.append(vid)
                refs = []
                if isinstance(spec, str):
                    refs = [spec]
                elif isinstance(spec, dict):
                    refs = ([spec.get("ref_wav")] if isinstance(spec.get("ref_wav"), str) else []) + \
                        [r for r in (spec.get("ref_wavs") or []) if isinstance(r, str)]
                hidden |= {Path(r.replace("\\", "/")).stem for r in refs}
    except (OSError, ValueError):
        pass
    ids = list(aliases)
    try:
        for p in sorted(VOICES_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in VOICE_EXTS and VOICE_ID.match(p.stem) \
                    and p.stem not in hidden and p.stem not in ids:
                ids.append(p.stem)
    except OSError:
        pass
    ids = [i for i in ids if VOICE_ID.match(i)]
    order = list(VOICE_LABELS)
    ids.sort(key=lambda i: order.index(i) if i in order else len(order))  # 同梱の声を先に、利用者の声は名前順のまま後ろへ
    return [{"id": i, "label": VOICE_LABELS.get(i, i)} for i in ids]


def validate_config_updates(upd, voices):
    if not isinstance(upd, dict):
        raise ApiError(400, "config の形が違います")
    out = {}
    for k, v in upd.items():
        if k not in EDITABLE:
            raise ApiError(400, f"変更できない項目です: {k}")
        if k in ("speak", "speakProgress", "speakTyped", "ttsHighPerformance", "autoSend", "wakeWord", "claudeWake", "copilotWake"):
            ok = isinstance(v, bool)
        elif k in ("wakeName", "copilotWakeName"):
            ok = isinstance(v, str)
        elif k in ("wakeHeard", "copilotWakeHeard"):
            ok = isinstance(v, list) and all(isinstance(x, str) for x in v)
        elif k == "wakeReply":  # 空なら「ピッ」。読み上げに渡すので、タグになる記号は使わせない
            ok = isinstance(v, str) and len(v.strip()) <= 40 and not BAD_READING.search(v)
            if ok:
                v = v.strip()
        elif k == "voice":
            ok = isinstance(v, str) and v in {x["id"] for x in voices}
        elif k in ("speed", "volume"):
            lo, hi = (0.7, 2.0) if k == "speed" else (0.0, 1.0)
            ok = isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi
            if ok:
                v = round(float(v), 3)
        elif k == "numSteps":  # 画面の選択肢は 10〜40。範囲は手で書いた値も通すため広くしてある
            ok = isinstance(v, int) and not isinstance(v, bool) and 4 <= v <= 60
        elif k == "maxChars":
            ok = isinstance(v, int) and not isinstance(v, bool) and 50 <= v <= 3000
        elif k == "speakPauseMinutes":  # 0 は自動では戻らない
            ok = isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1440
        else:  # pushToTalkKey
            ok = isinstance(v, str) and v in KEYS
        if not ok:
            raise ApiError(400, f"値が正しくありません: {k}")
        out[k] = v
    return out


def save_config(updates):
    with write_lock:
        try:
            text, bom = read_text_keep(CONFIG)
            before = json.loads(text)
            if not isinstance(before, dict):
                raise ValueError("オブジェクトではありません")
        except Exception as e:
            raise ApiError(409, f"config.json が壊れているため保存しません({e})。直してから開き直してください。")
        # 変わった項目だけを書く(他の画面が先に変えた項目を戻さない)
        updates = {k: v for k, v in updates.items() if before.get(k, object()) != v or k not in before}
        if not updates:
            return
        new = patch_config_text(text, updates)
        expect = dict(before, **updates)
        if json.loads(new) != expect:
            raise ApiError(500, "書き換えの結果が想定と違うため、保存しませんでした")
        atomic_write(CONFIG, new, bom)


# ---------------- 辞書 ----------------

def load_readings_files():
    """(標準, 自分用, 自分用のエラー)。自分用が壊れていたら空にしてエラー文を返す。"""
    default = speak.read_readings_file(speak.READINGS_DEFAULT)
    try:
        return default, speak.read_readings_file(speak.READINGS_USER, optional=True), None
    except Exception as e:
        return default, {}, f"readings.json を読めません({e})。直すまで、辞書は保存できません。"


def check_diff(diff, default_norm):
    if not isinstance(diff, dict):
        raise ApiError(400, "readings の形が違います")
    sets, dels = diff.get("set", {}), diff.get("delete", [])
    if not isinstance(sets, dict) or not isinstance(dels, list) or not all(isinstance(d, str) for d in dels):
        raise ApiError(400, "readings の形が違います")
    clean = {}
    for k, v in sets.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ApiError(400, "readings の形が違います")
        k, v = k.strip(), v.strip()
        if not k or len(k) > 100 or len(v) > 200:
            raise ApiError(400, "表記は1〜100文字、読みは200文字までです")
        if BAD_READING.search(k) or BAD_READING.search(v):
            raise ApiError(400, "表記と読みには [ ] < > と改行を使えません")
        if v == "" and speak.norm_key(k) not in default_norm:
            raise ApiError(400, f"読みが空です: {k}")
        clean[k] = v
    return clean, dels


def apply_diff(user, clean_sets, dels, default):
    """自分用の辞書に差分を当てる。標準と同じ表記・同じ読みになるものは、自分用に残さない。"""
    dnorm = {speak.norm_key(k): v for k, v in default.items() if k.strip()}
    sets = {speak.norm_key(k): (k, v) for k, v in clean_sets.items()}
    drop = {speak.norm_key(k) for k in dels}
    out, seen = {}, set()
    for k, v in user.items():
        n = speak.norm_key(k)
        if n in seen:
            continue
        if n in sets:
            seen.add(n)
            k2, v2 = sets.pop(n)
            if dnorm.get(n) != v2:
                out[k2] = v2
        elif n not in drop:
            out[k] = v
    for n, (k, v) in sets.items():
        if dnorm.get(n) != v:
            out[k] = v
    return out


def save_readings(diff):
    with write_lock:
        default, user, err = load_readings_files()
        if err:
            raise ApiError(409, err)
        default_norm = {speak.norm_key(k) for k in default}
        sets, dels = check_diff(diff, default_norm)
        new = apply_diff(user, sets, dels, default)
        if new == user:
            return
        bom = False
        if speak.READINGS_USER.exists():
            bom = read_text_keep(speak.READINGS_USER)[1]
        text = json.dumps(new, ensure_ascii=False, indent=2) + "\n"
        json.loads(text)
        atomic_write(speak.READINGS_USER, text, bom)


def readings_view():
    default, user, err = load_readings_files()
    dnorm = {speak.norm_key(k): v for k, v in default.items() if k.strip()}
    last = {}
    for k, v in user.items():  # 正規化して同じ表記が複数あるときは、読み上げ(merge_readings)と同じく後のものが勝つ
        if k.strip():
            n = speak.norm_key(k)
            last.pop(n, None)
            last[n] = (k, v)
    mine = [{"k": k, "v": v, "n": n, "overrides": n in dnorm} for n, (k, v) in last.items()
            if not (n in dnorm and dnorm[n] == v)]  # 旧版の写しなど、標準と同じものは出さない
    return {"user": mine, "default": [{"k": k, "v": v, "n": speak.norm_key(k)} for k, v in default.items() if k.strip()]}, err


# ---------------- 読み上げサーバーの状態、試聴 ----------------

def tts_status():
    cfg, _ = load_cfg_safe()
    url = (cfg or {}).get("ttsUrl") or "http://127.0.0.1:8088/v1/audio/speech"
    try:
        u = urlparse(url)
        with socket.create_connection((u.hostname, u.port or 80), timeout=0.5):
            return {"state": "ok", "reason": ""}
    except Exception:
        pass
    if not SERVER_PY.exists():
        return {"state": "none", "reason": "読み上げは入っていません(インストール時に入れていません)。試聴は使えません。"}
    return {"state": "down", "reason": "読み上げサーバーが準備中か停止中です。VS Code で Claude Code の会話を始めると使えます。"}


def preview(body, voices):
    import numpy as np
    if tts_status()["state"] != "ok":
        raise ApiError(503, tts_status()["reason"])
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ApiError(400, "試聴する文章がありません")
    if len(text) > PREVIEW_MAX:
        raise ApiError(400, f"文章は{PREVIEW_MAX}文字までです")
    cfg, err = load_cfg_safe()
    if err:
        raise ApiError(409, err)
    # 画面から来た値(変えたもの)だけを検証して使い、来なかった項目は今の config.json の値を使う
    sent = {k: body[k] for k in ("voice", "speed", "volume", "numSteps") if k in body}
    if "voice" in sent and not (isinstance(sent["voice"], str) and sent["voice"] in {x["id"] for x in voices}):
        raise ApiError(400, "その声は voices フォルダにありません")
    upd = validate_config_updates(sent, voices)
    cfg = dict(cfg, **upd)
    for k, default in (("voice", "default"), ("speed", 1.0), ("volume", 1.0)):
        cfg.setdefault(k, default)
    if cfg["voice"] not in {x["id"] for x in voices}:
        raise ApiError(400, f"いまの声({cfg['voice']})が voices フォルダにありません。声を選び直してください")
    default, user, _ = load_readings_files()
    if "readings" in body:
        sets, dels = check_diff(body["readings"], {speak.norm_key(k) for k in default})
        user = apply_diff(user, sets, dels, default)
    readings = speak.merge_readings(default, user)
    spoken = speak.to_speech(text, readings)
    chunks = speak.to_chunks(spoken, cfg.get("maxChars", 400)) if spoken.strip() else []
    if not chunks:
        raise ApiError(400, "読み上げる文字がありません")
    if not preview_lock.acquire(blocking=False):
        raise ApiError(429, "ほかの試聴を合成中です。少し待ってください")
    try:
        parts, rate = [], None
        for chunk in chunks:
            data = speak.synthesize(chunk, cfg)
            audio, r = speak.prepare(data, cfg.get("trimTail", True) and not speak.ends_short(chunk), cfg)
            if rate not in (None, r):
                raise ApiError(500, "音声の形式が揃いません")
            rate = r
            parts.append(audio)
        audio = np.concatenate(parts)
    except ApiError:
        raise
    except Exception as e:
        log(f"settings_app 試聴失敗: {e!r}")
        raise ApiError(502, "合成に失敗しました。読み上げサーバーの状態を確かめてください")
    finally:
        preview_lock.release()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(audio.astype(np.int16).tobytes())
    return buf.getvalue()


# ---------------- 状態 ----------------

def build_state():
    cfg, cfg_err = load_cfg_safe()
    voices = voice_list()
    current = {k: cfg.get(k) for k in EDITABLE if k in cfg} if cfg else None
    if current is not None:  # 古い config.json にない呼びかけの項目は、既定値で見せる(触らない限り保存しない)
        for k in wake.WAKE_KEYS:
            current.setdefault(k, wake.setting(cfg, k))
    if current and current.get("voice") and current["voice"] not in {v["id"] for v in voices}:
        voices.append({"id": current["voice"], "label": current["voice"]})
    try:
        readings, r_err = readings_view()
    except Exception as e:
        readings, r_err = {"user": [], "default": []}, f"標準の辞書(readings-default.json)を読めません({e})"
    return {"config": current, "configError": cfg_err, "voices": voices, "keys": list(KEYS),
            "readings": readings, "readingsError": r_err, "tts": tts_status(),
            "limits": {"previewMax": PREVIEW_MAX}, "wake": wake_info()}


# ---------------- 呼びかけの名前 ----------------

def wake_info():
    try:
        keys = (Path(os.environ["APPDATA"]) / "Code" / "User" / "keybindings.json").read_text(encoding="utf-8-sig")
        bound = wake.key_is_bound(keys, "ctrl+alt+shift+f11")
    except (KeyError, OSError, ValueError):
        bound = None  # 読めないので分からない
    return {"defaults": {"claude": wake.DEFAULTS["wakeName"], "copilot": wake.DEFAULTS["copilotWakeName"]},
            "limits": {"nameMin": wake.NAME_MIN, "nameMax": wake.NAME_MAX},
            "copilotKey": bound}


def save_updates(upd):
    """画面から来た変更を検証する。呼びかけの名前を変えたときは、合わせて書く値(wakeWords など)もここで決める。"""
    if not any(k in upd for k in wake.WAKE_KEYS):
        return upd
    cfg, err = load_cfg_safe()
    if err:
        raise ApiError(409, err)
    try:
        return wake.apply_changes(cfg, upd)
    except wake.WakeError as e:
        raise ApiError(400, str(e))


class MicSource:
    """マイクから 512 サンプルずつ渡す。試験では、同じ形の別の供給元に差し替える(listen_source)。"""

    def __enter__(self):
        import sounddevice as sd
        self.blocks = queue.Queue()
        try:
            self.stream = sd.InputStream(samplerate=16000, channels=1, dtype="float32", blocksize=512,
                                         callback=lambda data, *_: self.blocks.put(data[:, 0].copy()))
            self.stream.start()
        except Exception as e:
            raise ApiError(503, f"マイクを開けませんでした({e})")
        return self

    def read(self):
        """次の1ブロック。音が届かなければ None。"""
        try:
            return self.blocks.get(timeout=LISTEN_STALL)
        except queue.Empty:
            return None

    def __exit__(self, *exc):
        self.stream.stop()
        self.stream.close()


listen_source = MicSource
wake_models = {}


def load_wake_models(cfg):
    import listen
    model = listen.load_model({**cfg, "sttModel": cfg.get("wakeModel", "parakeet-ja"),
                               "sttThreads": cfg.get("sttThreads", 4)})
    return model, listen.Segmenter()


def wake_prepare(main=False):
    """音声認識モデルを読み込む(数秒かかる)。このプロセスで1回だけ。
    main なら、sttModel が wakeModel と違うときだけ、そちらも読む(「試しに話す」が、本番と同じく本認識の結果も見るため)。"""
    with prepare_lock:
        cfg, err = load_cfg_safe()
        if err:
            raise ApiError(409, err)
        try:
            if "model" not in wake_models:
                wake_models["model"], wake_models["segmenter"] = load_wake_models(cfg)
            if main and cfg.get("sttModel", "parakeet-ja") != cfg.get("wakeModel", "parakeet-ja"):
                name = cfg.get("sttModel", "parakeet-ja")
                if wake_models.get("main", (None,))[0] != name:
                    import listen
                    wake_models["main"] = (name, listen.load_model({**cfg, "sttModel": name, "sttThreads": cfg.get("sttThreads", 4)}))
        except ApiError:
            raise
        except Exception as e:
            log(f"settings_app 呼びかけの準備に失敗: {type(e).__name__}")
            raise ApiError(500, "音声認識モデルを読み込めませんでした。詳細は voice.log にあります")


def record_once(source):
    """1発話を切り出す。LISTEN_WAIT 秒のあいだ話し始めなければ None。必ず source を閉じる。"""
    import listen
    seg = wake_models["segmenter"]
    seg.reset()
    silent = 0.0
    with source() as src:
        while True:
            block = src.read()
            if block is None:
                raise ApiError(503, "マイクから音が届きません。マイクの設定を確かめてください")
            found = seg.feed(block)
            if found:
                if found[1] >= 0.25:  # ごく短い雑音は発話とみなさない
                    return found[0]
            elif seg.segment is None:
                silent += len(block) / listen.RATE
                if silent >= LISTEN_WAIT:
                    return None
            else:
                silent = 0.0


def wake_config(body, extra=()):
    """画面から来た未保存の名前・表記を検証し、判定に使う config(今の config.json に重ねたもの)を返す。"""
    snap = body.get("config")
    if not isinstance(snap, dict) or set(snap) - set(wake.WAKE_KEYS) - set(extra):
        raise ApiError(400, "config の形が違います")
    snap = validate_config_updates(snap, [])
    cfg, err = load_cfg_safe()
    if err:
        raise ApiError(409, err)
    try:
        return {**cfg, **wake.apply_changes(cfg, snap)}
    except wake.WakeError as e:
        raise ApiError(400, str(e))


def listen_job(work, what):
    """マイクを使う作業を、同時に1件だけ実行する。認識した文は、ログに残さない(例外の種類だけ書く)。"""
    if "model" not in wake_models:
        raise ApiError(409, "準備ができていません。先に準備を呼んでください")
    if not listen_lock.acquire(blocking=False):
        raise ApiError(429, "ほかの聞き取りが終わるまで待ってください")
    try:
        return work()
    except ApiError:
        raise
    except Exception as e:
        log(f"settings_app {what}に失敗: {type(e).__name__}")
        raise ApiError(500, f"{what}に失敗しました。詳細は voice.log にあります")
    finally:
        listen_lock.release()


def timeout_reply(extra=None):
    return {"status": "timeout", "text": "", "message": f"聞き取れませんでした({LISTEN_WAIT}秒間、声がありませんでした)", **(extra or {})}


def wake_listen(body):
    """マイクを開いて1発話を聞き取り、呼びかけの判定に使うモデルで文字にする。画面の未保存の名前・表記で判定する。"""
    import listen
    target = body.get("target")
    if target not in wake.TARGETS:
        raise ApiError(400, "宛先が正しくありません")
    cfg = wake_config(body)
    if target not in wake.target_ids(cfg):
        raise ApiError(400, "この呼びかけはオフになっています")

    def work():
        audio = record_once(listen_source)
        if audio is None:
            return timeout_reply({"reacts": None})
        text = listen.transcribe(wake_models["model"], audio, {**cfg, "sttPrompt": wake.gate_prompt(cfg)})
        return wake.check_register(cfg, target, text)
    return listen_job(work, "聞き取り")


def wake_try(body):
    """試しに話す。1発話を聞き取り、画面の未保存の名前・表記で、本番(WakeListener.handle)と同じ判定をする。何も登録・保存しない。"""
    import listen
    cfg = wake_config(body, extra=("wakeWord",))
    if not wake.target_ids(cfg):
        raise ApiError(400, "呼びかけがオフになっています")
    same = cfg.get("sttModel", "parakeet-ja") == cfg.get("wakeModel", "parakeet-ja")
    if not same and wake_models.get("main", (None,))[0] != cfg.get("sttModel", "parakeet-ja"):
        raise ApiError(409, "準備ができていません。先に準備を呼んでください")

    def work():
        audio = record_once(listen_source)
        if audio is None:
            return timeout_reply({"result": None})
        gate = wake_models["model"]
        gate_text = listen.transcribe(gate, audio if same else audio[:listen.RATE * 5], {**cfg, "sttPrompt": wake.gate_prompt(cfg)})
        main = None if same else (lambda: listen.transcribe(wake_models["main"][1], audio, {**cfg, "sttPrompt": ""}))
        kind, target, rest, text = wake.judge(gate_text, cfg, main)
        return {"status": "ok", "result": kind, "target": target, "rest": rest, "text": text}
    return listen_job(work, "聞き取り")


# ---------------- 生存の管理 ----------------

class Lifetime:
    def __init__(self):
        self.lock = threading.Lock()
        self.clients = {}
        self.born = time.time()
        self.ever = False
        self.empty_since = None

    def touch(self, cid):
        with self.lock:
            self.clients[cid] = time.time()
            self.ever, self.empty_since = True, None

    def close(self, cid):
        with self.lock:
            self.clients.pop(cid, None)
            if self.ever and not self.clients and self.empty_since is None:
                self.empty_since = time.time()

    def tick(self, gap):
        """終わるべきなら True。gap は前回の確認からの経過のうち、通常を超えた分(スリープ復帰)。"""
        now = time.time()
        with self.lock:
            if gap > 0:  # 止まっていた間は数えない
                self.born += gap
                self.clients = {c: t + gap for c, t in self.clients.items()}
                if self.empty_since is not None:
                    self.empty_since += gap
            self.clients = {c: t for c, t in self.clients.items() if now - t < STALE}
            if not self.ever:
                return now - self.born >= START_WAIT
            if not self.clients:
                if self.empty_since is None:
                    self.empty_since = now
                return now - self.empty_since >= GRACE
            self.empty_since = None
            return False


def monitor(server, life):
    last = time.time()
    while True:
        time.sleep(1)
        now = time.time()
        gap = max(0.0, now - last - 1) if now - last > GAP_LIMIT else 0.0
        last = now
        if life.tick(gap):
            server.shutdown()
            return


# ---------------- HTTP ----------------

class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # pythonw では標準エラーがない
        log(f"settings_app エラー: {traceback.format_exc()}")


def make_handler(port, token, nonce, life):
    host = f"127.0.0.1:{port}"
    origin = f"http://{host}"
    page = None

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):  # pythonw では sys.stderr が None
            pass

        def log_error(self, fmt, *args):
            try:
                log("settings_app: " + (fmt % args))
            except Exception:
                pass

        def send_all(self, status, ctype, data, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                             "connect-src 'self'; media-src blob:; base-uri 'none'; form-action 'none'; "
                             "frame-ancestors 'none'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, status, obj):
            self.send_all(status, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode())

        def guard(self, post):
            if self.headers.get("Host") != host:
                raise ApiError(403, "Host が違います")
            o = self.headers.get("Origin")
            if o is not None and o != origin:
                raise ApiError(403, "Origin が違います")

        def api_auth(self):
            got = self.headers.get(TOKEN_HEADER) or ""
            if not secrets.compare_digest(got.encode(), token.encode()):
                raise ApiError(401, "認証できません。スタートメニューから開き直してください")

        def read_body(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise ApiError(411, "Content-Length が必要です")
            if length < 0 or length > MAX_BODY:
                raise ApiError(413, "本文が大きすぎます")
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ApiError(400, "JSON ではありません")
            if not isinstance(body, dict):
                raise ApiError(400, "JSON の形が違います")
            return body

        def do_GET(self):
            try:
                self.guard(False)
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    nonlocal page
                    if page is None:
                        page = HTML.read_text(encoding="utf-8").replace("__NONCE__", nonce).encode()
                    return self.send_all(200, "text/html; charset=utf-8", page)
                if path == "/api/state":
                    self.api_auth()
                    return self.send_json(200, build_state())
                if path == "/api/tts":
                    self.api_auth()
                    return self.send_json(200, tts_status())
                raise ApiError(404, "ありません")
            except ApiError as e:
                self.send_json(e.status, {"error": e.message})
            except Exception as e:
                log(f"settings_app GET エラー: {e!r}")
                self.send_json(500, {"error": "内部エラーです"})

        def drain(self):
            """本文を読まずに返すと、接続が切れて応答が届かないことがあるので、上限までは読み捨てる。"""
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if 0 < n <= MAX_BODY:
                    self.rfile.read(n)
            except (ValueError, OSError):
                pass

        def do_POST(self):
            try:
                try:
                    self.guard(True)
                    self.api_auth()
                except ApiError:
                    self.drain()
                    raise
                path = urlparse(self.path).path
                body = self.read_body()
                if path == "/api/alive":
                    cid = body.get("id")
                    if not isinstance(cid, str) or not 0 < len(cid) <= 64:
                        raise ApiError(400, "id が正しくありません")
                    (life.close if body.get("closing") is True else life.touch)(cid)
                    return self.send_json(200, {"ok": True})
                if path == "/api/save":
                    unknown = set(body) - {"config", "readings"}
                    if unknown:
                        raise ApiError(400, "知らない項目です")
                    voices = voice_list()
                    upd = save_updates(validate_config_updates(body.get("config", {}), voices))
                    if "readings" in body:  # 先に検証して、片方だけ保存される状態を避ける
                        default, user, err = load_readings_files()
                        if err:
                            raise ApiError(409, err)
                        check_diff(body["readings"], {speak.norm_key(k) for k in default})
                    if upd:
                        save_config(upd)
                    if "readings" in body:
                        save_readings(body["readings"])
                    return self.send_json(200, {"ok": True, "state": build_state()})
                if path == "/api/wake/prepare":
                    wake_prepare(main=body.get("main") is True)
                    return self.send_json(200, {"ok": True})
                if path == "/api/wake/listen":
                    return self.send_json(200, wake_listen(body))
                if path == "/api/wake/try":
                    return self.send_json(200, wake_try(body))
                if path == "/api/preview":
                    return self.send_all(200, "audio/wav", preview(body, voice_list()))
                raise ApiError(404, "ありません")
            except ApiError as e:
                self.send_json(e.status, {"error": e.message})
            except Exception as e:
                log(f"settings_app POST エラー: {e!r}")
                self.send_json(500, {"error": "内部エラーです"})

    return Handler


def message_box(text):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "音声チャットの設定", 0x10)
    except Exception:
        pass


def main():
    argv = sys.argv[1:]
    url_file = argv[argv.index("--url-file") + 1] if "--url-file" in argv else None
    try:
        if not HTML.exists():
            raise FileNotFoundError(f"settings.html がありません: {HTML}")
        token, nonce, life = secrets.token_urlsafe(32), secrets.token_urlsafe(16), Lifetime()
        server = Server(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = server.server_address[1]
        server.RequestHandlerClass = make_handler(port, token, nonce, life)
        url = f"http://127.0.0.1:{port}/#t={token}"
        threading.Thread(target=monitor, args=(server, life), daemon=True).start()
        if url_file:
            Path(url_file).write_text(url, encoding="utf-8")
        if "--no-browser" not in argv and not webbrowser.open(url):
            raise RuntimeError("ブラウザを開けませんでした")
        life.born = time.time()
        server.serve_forever()
    except Exception as e:
        log(f"settings_app 起動失敗: {e!r}")
        message_box(f"設定画面を開けませんでした。\n{e}\n詳細は voice\\voice.log にあります。")


if __name__ == "__main__":
    main()
