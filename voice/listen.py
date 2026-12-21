"""声をローカルで文字にして、VS Code のチャット欄に入力する。

話し方は2つ。キーを押しながら話すか、「クロード君、〇〇して」と呼びかける。
キーを押して話した声は、通常は Claude Code へ入る。呼びかけは名前で入力先が変わり、
「クロード君」なら Claude Code、「コパイロット君」なら Copilot Chat へ入る(名前は設定画面で変えられる)。
キーを押して話すときも、「コパイロット君、〇〇」で始まっていれば呼びかけを除いて Copilot Chat へ入る。
"""
import ctypes
import json
import os
import queue
import re
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from pathlib import Path

import numpy as np
import sounddevice as sd

import clipboard
from common import (HERE, KEYS, clear_pause, is_down, is_playing, load_config, log, pause_minutes, set_pause,
                    user32)
from wake import (DEFAULT_REPLY, TARGETS, find_call, gate_prompt, key_is_bound, label, route_manual,
                  speak_command, strip_call, target_ids)

RATE = 16000
MIN_SECONDS = 0.4  # これより短い押下は「読み上げを止めるだけ」とみなす
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def press(*keys):
    """キーを順に押し、逆順に離す。"""
    steps = [(k, 0) for k in keys] + [(k, 2) for k in reversed(keys)]
    events = (INPUT * len(steps))()
    for event, (vk, up) in zip(events, steps):
        event.type = 1
        event.ki = KEYBDINPUT(vk, 0, up, 0, 0)
    if user32.SendInput(len(steps), events, ctypes.sizeof(INPUT)) != len(steps):
        raise ctypes.WinError(ctypes.get_last_error())


def paste(text):
    """1文字ずつ送ると日本語入力がかなと漢字の順番を入れ替えるため、まとめて貼り付ける。"""
    with clipboard.holding(text):
        press(0x11, 0x56)  # Ctrl+V
        time.sleep(0.5)


# 入力先ごとの、チャット欄へ移るキー(keybindings.json で割り当てる)と、移った後の待ち時間。
# Copilot のチャットは閉じた状態から開くことがあるので、長めに待つ
FOCUS = {"claude": (0x7B, 0.4), "copilot": (0x7A, 1.0)}  # F12 / F11 に Ctrl+Alt+Shift
COPILOT_KEY = "ctrl+alt+shift+f11"


def copilot_key_ready():
    """Copilot 宛てに送ってよいか。(可否, 送れない理由)。
    割り当てがないまま送ると、カーソルのある場所(ターミナルなど)に貼り付けて Enter を押してしまう。"""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return False, "APPDATA が分からないため、キー割り当てを確かめられません。"
    path = Path(appdata) / "Code" / "User" / "keybindings.json"
    try:
        bound = key_is_bound(path.read_text(encoding="utf-8-sig"), COPILOT_KEY)
    except (OSError, ValueError) as e:
        return False, f"keybindings.json を読めないため、キー割り当てを確かめられません({e})。"
    if not bound:
        return False, "Ctrl+Alt+Shift+F11 の割り当てが keybindings.json にありません(install の key-add で足せます)。"
    return True, ""


def copilot_blocked():
    """Copilot 宛てに送れないなら、低い音と理由を出して True を返す。"""
    ok, why = copilot_key_ready()
    if not ok:
        beep(330)
        print(f"Copilot へ入力しませんでした。{why}", flush=True)
        log(f"Copilot へ入力しませんでした。{why}")
    return not ok


def mark_voice(text, target, cfg):
    """声で送った印を残す。フックが、文字で打った指示と区別するのに使う(speakTyped)。書けなくても入力は続ける。"""
    try:
        tmp = HERE / ".voice_sent.json.tmp"
        tmp.write_text(json.dumps({"text": text, "t": time.time(), "target": target, "autoSend": cfg["autoSend"]},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, HERE / ".voice_sent.json")
    except OSError as e:
        log(f"声で送った印を書けませんでした: {e!r}")


def submit(text, cfg, target="claude"):
    if not vscode_is_active():
        beep(330)
        print("VS Codeが前面にないため入力しませんでした。", flush=True)
        return
    if target == "copilot" and copilot_blocked():
        return
    vk, wait = FOCUS[target]
    press(0x11, 0x12, 0x10, vk)
    time.sleep(wait)
    mark_voice(text, target, cfg)
    paste(text)
    if cfg["autoSend"]:
        press(0x0D)


def vscode_is_active():
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
    handle = kernel32.OpenProcess(0x1000, False, pid.value)
    if not handle:
        return False
    try:
        buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        return buf.value.lower().endswith("\\code.exe")
    finally:
        kernel32.CloseHandle(handle)


def beep(freq):
    """合図の音。短い音はスピーカーの起動に間に合わず消えるため、前後に無音を足す。"""
    rate = 48000
    n = int(rate * 0.12)
    tone = np.sin(2 * np.pi * freq * np.arange(n) / rate) * np.hanning(n) * 0.3
    sd.play(np.concatenate([np.zeros(rate // 10), tone, np.zeros(rate // 4)]).astype(np.float32), rate)


def run_speak_command(cmd):
    """声での読み上げの一時停止・再開。止めるときは、読み上げ中の音と順番待ちも止める(右Ctrlと同じ仕組み)。"""
    if cmd == "pause":
        minutes = pause_minutes(load_config())  # 読み上げだけの項目なので、起動時の設定ではなく今の値を読む
        until = set_pause(minutes)
        import speak
        speak.CURRENT.write_text("")
        speak.clear_queue()
        speak.CURRENT.write_text("")
        beep(440)
        end = "解除するまで" if until == float("inf") else f"{time.strftime('%H:%M', time.localtime(until))} まで"
        message = f"[読み上げ停止 〜{end}]" if minutes else f"[読み上げ停止 {end}]"
    else:
        clear_pause()
        beep(1320)
        message = "[読み上げ再開]"
    print(message, flush=True)
    log(message)


def spoken_command(text, cfg):
    """押して話した文が読み上げの命令か。呼びかけの名前から始まっていれば、それを除いた続きで判定する。"""
    cmd = speak_command(text)
    if cmd is None:
        found = find_call(text, cfg)
        cmd = speak_command(found[1]) if found else None
    return cmd


REPLY_WAV = HERE / ".wakereply.wav"  # 名前だけ呼ばれたときの返事の声(合成済み)。ドット始まりなので配布には入らない
REPLY_KEY = HERE / ".wakereply.key"  # 上の wav を作ったときの言葉と声の設定。今の設定と違えば作り直す
REPLY_VOICE_KEYS = ("voice", "speed", "volume", "numSteps", "trimTail", "maxChars")
REPLY_RETRY = 15  # 準備できるまで、または設定が変わったかを確かめる間隔(秒)


def reply_plan(cfg):
    """返事として読む文と、キャッシュの照合用の値。(照合値, 読む文)。空文字なら None(「ピッ」を使う)。
    辞書で読みを直した後の文で照合するので、辞書の変更でも作り直す。"""
    import hashlib
    import json

    import speak
    text = cfg.get("wakeReply", DEFAULT_REPLY)
    spoken = speak.to_speech(text, speak.load_readings()) if isinstance(text, str) and text.strip() else ""
    if not spoken:
        return None
    mine = json.dumps([spoken] + [cfg.get(k) for k in REPLY_VOICE_KEYS], ensure_ascii=False)
    return hashlib.sha1(mine.encode("utf-8")).hexdigest(), spoken


class WakeReply:
    """名前だけ呼ばれたときの返事の声。読み上げサーバーで先に合成して置き、呼びかけ時は再生するだけにする。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.audio = None  # (照合値, 音声, レート)

    def start(self):
        threading.Thread(target=self.keep, daemon=True).start()

    def get(self, cfg):
        """今の設定に合う音声 (音声, レート)。まだ作れていない・設定と合わなければ None。"""
        plan = reply_plan(cfg)
        with self.lock:
            if plan and self.audio and self.audio[0] == plan[0]:
                return self.audio[1], self.audio[2]
        return None

    def keep(self):
        """サーバーが起動していなくても、できるまで繰り返す。設定が変わったときも作り直す。"""
        last_error = None
        while True:
            try:
                cfg = load_config()
                plan = reply_plan(cfg)
                with self.lock:
                    have = self.audio and self.audio[0]
                if plan and plan[0] != have:
                    if not self.load_disk(plan[0]):
                        self.build(cfg, plan)
                        print("呼びかけの返事の声を作りました。", flush=True)
                last_error = None
            except Exception as e:
                if repr(e) != last_error:  # 同じ失敗を15秒おきに書かない
                    last_error = repr(e)
                    log(f"呼びかけの返事の合成に失敗(「ピッ」で代用し、再試行します): {last_error}")
            time.sleep(REPLY_RETRY)

    def load_disk(self, key):
        import wave
        try:
            if REPLY_KEY.read_text(encoding="utf-8") != key:
                return False
            with wave.open(str(REPLY_WAV)) as w:
                rate = w.getframerate()
                audio = np.frombuffer(w.readframes(w.getnframes()), np.int16)
        except (OSError, EOFError, wave.Error):
            return False
        with self.lock:
            self.audio = (key, audio, rate)
        return True

    def build(self, cfg, plan):
        import wave

        import speak
        key, spoken = plan
        parts, rate = [], None
        for chunk in speak.to_chunks(spoken, cfg.get("maxChars", 400)):
            data = speak.synthesize(chunk, cfg)
            audio, r = speak.prepare(data, cfg.get("trimTail", True) and not speak.ends_short(chunk), cfg)
            if rate not in (None, r):
                raise ValueError("音声の形式が揃いません")
            rate = r
            parts.append(audio)
        audio = np.concatenate(parts).astype(np.int16)
        tmp = REPLY_WAV.with_name(REPLY_WAV.name + ".tmp")
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(audio.tobytes())
        REPLY_KEY.unlink(missing_ok=True)  # 途中で止まっても、新旧が混ざった組みは使わない
        os.replace(tmp, REPLY_WAV)
        REPLY_KEY.write_text(key, encoding="utf-8")
        with self.lock:
            self.audio = (key, audio, rate)



def record(vk):
    """キーが離されるまで録音する。Ctrl+C などの組み合わせなら None。"""
    blocks = []
    with sd.InputStream(samplerate=RATE, channels=1, dtype="float32",
                        callback=lambda data, *_: blocks.append(data.copy())):
        beep(880)
        start = time.time()
        while is_down(vk):
            if any(is_down(k) for k in range(0x20, 0x5B)):
                return None
            time.sleep(0.02)
        held = time.time() - start
        if held < MIN_SECONDS:
            return None
        time.sleep(0.15)
    return np.concatenate(blocks)[:, 0] if blocks else None


# Whisper が無音や雑音に対して出しがちな文。発話全体がこれだけなら、聞き取れなかったものとして扱う
PHANTOM = re.compile(
    r"(?:(?:最後まで)?ご(?:視聴|清聴|覧)(?:いただき)?(?:、)?(?:誠に)?ありがとうござい(?:ました|ます)"
    r"|(?:チャンネル登録|高評価)[^。]{0,12}お願い(?:いた)?します"
    r"|(?:また)?次の(?:動画|映像)でお会いしましょう)[\s。、.!?\uff01\uff1f]*")


class Parakeet:
    """日本語専用の高速な認識モデル。Whisper と違い、ヒント文は使えない。"""

    def __init__(self, threads):
        import sherpa_onnx
        folder = HERE / "models" / "parakeet-ja"
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
            model=str(folder / "model.int8.onnx"), tokens=str(folder / "tokens.txt"), num_threads=threads)

    def text(self, audio):
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        spans = get_speech_timestamps(audio, VadOptions(threshold=0.35, speech_pad_ms=300))
        if not spans:  # 無音を渡すと「うん」などを返すことがある
            return ""
        stream = self.recognizer.create_stream()
        stream.accept_waveform(RATE, audio[spans[0]["start"]:spans[-1]["end"]])
        self.recognizer.decode_stream(stream)
        return stream.result.text.strip()


def transcribe(model, audio, cfg):
    if isinstance(model, Parakeet):
        return model.text(audio)
    segments, _ = model.transcribe(audio, language="ja", beam_size=1, vad_filter=True, temperature=0,
                                   condition_on_previous_text=False,
                                   initial_prompt=cfg["sttPrompt"] or None)
    text = "".join(s.text for s in segments).strip()
    return "" if PHANTOM.fullmatch(text) else text


class Segmenter:
    """流れてくる音声から、話している区間だけを切り出す。"""
    BLOCK = 512      # 32ms
    END = 28         # 約0.9秒黙ったら話し終わり
    LONGEST = 940    # 30秒

    def __init__(self):
        from faster_whisper.vad import get_vad_model
        self.vad = get_vad_model()
        self.reset()

    def reset(self):
        self.recent = deque(maxlen=32)
        self.segment, self.quiet, self.voiced, self.count = None, 0, 0, 0

    def feed(self, block):
        """話し終わったら (音声, 話していた秒数) を返す。それ以外は None。"""
        self.recent.append(block)
        if self.segment is not None:
            self.segment.append(block)
        self.count += 1
        if self.count % 4 or len(self.recent) < 32:
            return None
        talking = self.vad(np.concatenate(self.recent)).ravel()[-4:].max() > 0.35
        if self.segment is None:
            if talking:
                self.segment, self.quiet, self.voiced = list(self.recent), 0, 4
            return None
        self.quiet = 0 if talking else self.quiet + 4
        self.voiced += 4 if talking else 0
        if self.quiet < self.END and len(self.segment) < self.LONGEST:
            return None
        result = np.concatenate(self.segment), self.voiced * self.BLOCK / RATE
        self.segment = None
        return result


class WakeListener(threading.Thread):
    """VS Code が前面にある間だけマイクを開き、呼びかけを待つ。"""
    WAIT = 8  # 「クロード君」だけ言った後、続きを待つ秒数

    def __init__(self, model, cfg, busy):
        super().__init__(daemon=True)
        self.model, self.cfg, self.busy = model, cfg, busy
        same = cfg["wakeModel"] == cfg["sttModel"]
        self.gate = model if same else load_model({**cfg, "sttModel": cfg["wakeModel"]})
        self.gate_cfg = {**cfg, "sttPrompt": gate_prompt(cfg)}
        self.segmenter = Segmenter()
        self.ptt = KEYS[cfg["pushToTalkKey"]]
        self.armed_until = 0
        self.armed_target = "claude"  # 名前だけ呼ばれて続きを待っている間の、入力先
        self.prompt_user = False  # 「続きをどうぞ」の合図を鳴らす予定
        self.reply_until = 0  # 返事の声を再生している間(と余韻)は、マイクの音を無視する
        self.reply = WakeReply()
        self.reply.start()

    def signal_wait(self):
        """名前だけ呼ばれた合図。返事の声があればそれを、なければ「ピッ」を鳴らす。"""
        try:
            found = self.reply.get(load_config())
        except Exception as e:
            log(f"呼びかけの返事を使えません(「ピッ」で代用): {e!r}")
            found = None
        if found is None:
            beep(880)
            return
        audio, rate = found
        end = time.time() + len(audio) / rate
        self.reply_until = end + 0.3  # 再生を始める前に決める。自分の声を呼びかけと聞き間違えない
        self.armed_until = max(self.armed_until, end + self.WAIT)  # 続きを待つ時間は、声が終わってから数える
        sd.play(audio, rate)

    def run(self):
        while True:
            try:
                if vscode_is_active():
                    self.listen()
            except Exception as e:
                log(f"ウェイクワード エラー: {e!r}")
                print(f"エラー: {e!r}", flush=True)
                time.sleep(3)
            time.sleep(0.3)

    def listen(self):
        blocks = queue.Queue()
        self.segmenter.reset()

        def on_audio(data, *_):
            now = time.time()
            blocks.put((data[:, 0].copy(), is_playing() or is_down(self.ptt) or now < self.reply_until, now))

        with sd.InputStream(samplerate=RATE, channels=1, dtype="float32",
                            blocksize=Segmenter.BLOCK, callback=on_audio):
            away_since = None
            while True:
                block, ignore, at = blocks.get(timeout=5)
                if ignore:  # 読み上げ中(返事の声を含む)か、キーを押して話している
                    self.segmenter.reset()
                else:
                    found = self.segmenter.feed(block)
                    if found:
                        self.handle(*found, at)
                # もう続きを話し始めていたら、声に重なるので鳴らさない
                if self.prompt_user and blocks.qsize() < 3:
                    self.prompt_user = False
                    if self.segmenter.segment is None:
                        self.signal_wait()
                if vscode_is_active():
                    away_since = None
                else:
                    away_since = away_since or time.time()
                    if time.time() - away_since > 2:
                        return

    def handle(self, audio, voiced, ended_at):
        debug = self.cfg.get("wakeDebug", False)  # 反応しなかった発話の理由を出す診断用
        if voiced < 0.25:
            if debug:
                print(f"[短すぎ {voiced:.1f}秒]", flush=True)
            return
        # 呼びかけの直後は何でも受け付けるので、ごく短い声や雑音は続きの言葉とみなさない
        armed = voiced >= 0.6 and ended_at - len(audio) / RATE < self.armed_until
        with self.busy:
            started = time.time()
            if not armed:
                once = self.gate is self.model  # 高速なモデルなら1回の認識で済ませる
                text = transcribe(self.gate, audio if once else audio[:RATE * 5], self.gate_cfg)
                found = find_call(text, self.cfg)
                if found is None:
                    if debug:
                        print(f"[判定外 {time.time() - started:.1f}秒] {text or '(聞き取れず)'}", flush=True)
                    return
                target, rest = found
                if not rest:
                    self.wait_for_more(target)
                    return
            if armed:  # 直前に呼びかけ済みなので、この発話に呼びかけがなくてもよい
                text = transcribe(self.model, audio, self.cfg)
                found = find_call(text, self.cfg)  # 待っている間に別の名前で呼ばれたら、そちらへ切り替える
                target, rest = found if found else (self.armed_target, text)
            else:  # ヒント文は、呼びかけの誤認や、ヒント文そのものの混入を招くので使わない
                if not once:
                    text = transcribe(self.model, audio, {**self.cfg, "sttPrompt": ""})
                found = strip_call(text, self.cfg, target)
                if found is None:
                    if debug:
                        print(f"[本認識で除外 {time.time() - started:.1f}秒] {text or '(聞き取れず)'}", flush=True)
                    return
                target, rest = found
            text, heard = rest, text
            if heard and not rest:  # もう一度呼びかけただけ
                self.wait_for_more(target)
                return
            if not text:  # 雑音だったので、待ち時間の残りで続きを待つ
                if debug:
                    print(f"[雑音扱い {time.time() - started:.1f}秒] (続きの言葉なし)", flush=True)
                return
            self.armed_until = 0
            cmd = speak_command(text)
            if cmd:  # 読み上げの命令は、どこへも送らない
                run_speak_command(cmd)
                return
            if target == "copilot" and copilot_blocked():  # 高い音を鳴らす前に断る
                if debug:
                    print(f"[Copilot宛てを断った] {text}", flush=True)
                return
            beep(880)
            print(f"[呼びかけ→{TARGETS[target]['label']}] {text}", flush=True)
            submit(text, self.cfg, target)

    def wait_for_more(self, target):
        if target == "copilot" and copilot_blocked():  # 続きを待っても送れない
            if self.cfg.get("wakeDebug", False):
                print("[Copilot宛てを断った] (続きを待たない)", flush=True)
            self.armed_until = 0
            return
        self.armed_until = time.time() + self.WAIT
        self.armed_target = target
        self.prompt_user = True
        print(f"[呼びかけ→{TARGETS[target]['label']}] 続きをどうぞ", flush=True)


def load_model(cfg):
    if cfg["sttModel"] == "parakeet-ja":
        return Parakeet(cfg["sttThreads"])
    from faster_whisper import WhisperModel
    args = dict(device="cpu", compute_type="int8", cpu_threads=cfg["sttThreads"])
    try:
        return WhisperModel(cfg["sttModel"], local_files_only=True, **args)
    except Exception:
        print("音声認識モデルをダウンロードします(初回のみ)...", flush=True)
        return WhisperModel(cfg["sttModel"], **args)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    mutex = kernel32.CreateMutexW(None, False, "vscalude-voice-listen")
    if ctypes.get_last_error() == 183:
        print("すでに別のウィンドウで起動しています。")
        return
    cfg = load_config()
    vk = KEYS[cfg["pushToTalkKey"]]
    print("音声認識モデルを読み込み中...", flush=True)
    model = load_model(cfg)
    busy = threading.Lock()  # 認識と入力は一度に1つだけ
    print(f"準備完了。[{cfg['pushToTalkKey']}] を押しながら話してください。", flush=True)
    if target_ids(cfg):  # 宛先がすべてオフなら、マイクを常時は開かない
        WakeListener(model, cfg, busy).start()
        for tid in target_ids(cfg):
            print(f"「{label(cfg, tid)}、〇〇して」と呼びかけても使えます({TARGETS[tid]['label']}へ入力)。", flush=True)
    while True:
        time.sleep(0.02)
        if not is_down(vk):
            continue
        try:
            audio = record(vk) if vscode_is_active() else None
            if audio is not None:
                with busy:
                    started = time.time()
                    text = transcribe(model, audio, cfg)
                    cmd = spoken_command(text, cfg) if text else None
                    target, sent = route_manual(text, cfg)
                    print(f"[{time.time() - started:.1f}秒] {text or '(聞き取れませんでした)'}"
                          + (f" → {TARGETS[target]['label']}" if text and target != "claude" else ""), flush=True)
                    if cmd:  # 読み上げの命令は、どこへも送らない
                        run_speak_command(cmd)
                    elif text and sent:
                        submit(sent, cfg, target)
                    else:
                        beep(330)
        except Exception as e:
            log(f"listen.py エラー: {e!r}")
            print(f"エラー: {e!r}", flush=True)
            beep(330)
        while is_down(vk):
            time.sleep(0.02)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
