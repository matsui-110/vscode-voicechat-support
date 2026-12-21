"""Claude Code のフックから呼ばれ、返答を Irodori-TTS で読み上げる。

Stop             : 返答を読み上げる(speakProgress が true なら、途中で読んだ分を除く)
UserPromptSubmit : 読み上げ中なら止める。順番待ちの分も捨てる。声で送ったか文字で送ったかを記録する
PreToolUse       : speakProgress が true のときだけ、作業の途中に書いたメッセージを読み上げる
speakTyped が false のとき、文字で送ったターンの Stop と PreToolUse は何も読まない
"""
import ctypes
import hashlib
import io
import json
import msvcrt
import os
import queue
import re
import sys
import threading
import time
import urllib.request
import uuid
import wave
import winsound

from common import HERE, KEYS, PLAYING, entrypoint_ok, is_down, load_config, log, speak_paused

CURRENT = HERE / ".speaking"  # 最新の読み上げID。書き換わったら古い読み上げは止まる
QUEUE = HERE / ".speakq"      # 順番待ちの札。1件1ファイルで、名前の順に読む(speakProgress が true のときだけ使う)
PROGRESS = HERE / ".progress.json"  # セッションごとの、どこまで読んだかの記録
PROGRESS_LOCK = HERE / ".progress.lock"
VOICE_MARK = HERE / ".voice_sent.json"  # listen.py が貼り付けの直前に書く、声で送った文の印
TURNS = HERE / ".turns.json"            # セッションごとの、直近のターンが文字で送られたかの記録
TURNS_LOCK = HERE / ".turns.lock"


# 声の見本には日本語しかなく、モデルは英字の読みが不安定。読みを決められるものはカタカナにして渡す
LETTER_NAMES = dict(zip(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "エー ビー シー ディー イー エフ ジー エイチ アイ ジェイ ケー エル エム エヌ オー ピー キュー アール エス ティー ユー ブイ"
    " ダブリュー エックス ワイ ゼット".split()))
# 日本語も \w に含まれるので、\b ではなく英数字だけで単語の境目を判定する
ACRONYM = re.compile(r"(?<![A-Za-z0-9])(?:([A-Z]{2,5})s?(?=(?:-?\d+)?(?![A-Za-z0-9]))|([A-Z]{1,5})(?=\d+(?![A-Za-z])))")


READINGS_DEFAULT = HERE / "readings-default.json"  # 標準の辞書。更新のたびに上書きされる
READINGS_USER = HERE / "readings.json"             # 自分用の辞書。標準より優先する


def norm_key(k):
    """辞書の表記の照合用。apply_readings と同じ正規化。"""
    return re.sub(r"\s+", " ", k.lower())


def read_readings_file(path, optional=False):
    """辞書ファイル(表記 → 読み)を読む。optional のとき、ファイルがなければ空。壊れていれば例外。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if optional:
            return {}
        raise
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise ValueError("表記と読みの対応(文字列どうし)になっていません")
    return data


def merge_readings(default, mine):
    """標準に自分用を重ねる。自分用が優先で、読みが空なら標準のその項目を使わない。"""
    table = {norm_key(k): v for k, v in default.items() if k.strip()}
    for k, v in mine.items():
        if k.strip():
            table[norm_key(k)] = v
    return {k: v for k, v in table.items() if v != ""}


def load_readings():
    """標準(readings-default.json)と自分用(readings.json)を合わせる。壊れていても、読める分で読み上げを続ける。"""
    try:
        default = read_readings_file(READINGS_DEFAULT)
    except Exception as e:
        log(f"readings-default.json を使えません。標準の辞書なしで続けます: {e!r}")
        default = {}
    try:
        mine = read_readings_file(READINGS_USER, optional=True)  # なくても正常
    except Exception as e:
        log(f"readings.json を使えません。標準の辞書だけで読み上げます: {e!r}")
        mine = {}
    return merge_readings(default, mine)


def apply_readings(text, readings):
    """辞書にある英字をカタカナにし、辞書にない大文字の略語は1文字ずつ読む形にする。"""
    table = {re.sub(r"\s+", " ", k.lower()): v for k, v in readings.items() if k.strip()}
    if table:
        words = [k for k in table if k[0] != "."]
        exts = [k for k in table if k[0] == "."]
        def alt(keys):  # 長い表記を先に試す
            return "|".join(re.escape(k).replace("\\ ", r"\s+") for k in sorted(keys, key=len, reverse=True))
        parts = []
        if words:
            parts.append(rf"(?<![A-Za-z0-9])({alt(words)})(?:e?s)?")  # 複数形の s は読みに出さない
        if exts:
            parts.append(rf"({alt(exts)})")  # 拡張子はファイル名の途中に付くので、左の境目は見ない
        pattern = re.compile("(?:" + "|".join(parts) + ")(?![A-Za-z0-9])", re.I)
        text = pattern.sub(lambda m: table[re.sub(r"\s+", " ", (m.group(1) or m.group(2)).lower())], text)
    return ACRONYM.sub(lambda m: "".join(LETTER_NAMES[c] for c in (m.group(1) or m.group(2))), text)


def strip_brackets(t):
    """サーバー(irodori_tts)は [...] を話し方のタグとしてそのまま扱う。かっこだけ外し、中身は読む。"""
    t = re.sub(r"\[\^[^\[\]]*\]", " ", t)           # 脚注の番号
    def pad(m):  # 前後が語のときだけ空白を入れ、語がくっついて読みが変わるのを防ぐ(句読点の前には入れない)
        head = " " if m.start() > 0 and re.match(r"[\w\[\]]", m.string[m.start() - 1]) else ""
        tail = " " if m.end() < len(m.string) and re.match(r"[\w\[\]]", m.string[m.end()]) else ""
        return head + m.group(1) + tail

    while True:                                         # 内側から外す(入れ子)
        new = re.sub(r"\[([^\[\]]*)\]", pad, t)
        if new == t:
            break
        t = new
    return t.replace("[", "").replace("]", "")          # 片方だけ残ったもの


def to_speech(md, readings=None):
    """Markdown から、声に出して意味のある部分だけを残す。"""
    t = re.sub(r"```.*?(```|\Z)", "\n", md, flags=re.S)
    t = re.sub(r"^\s*\|.*$", "", t, flags=re.M)               # 表
    t = re.sub(r"^\s*([-*_]\s*){3,}$", "", t, flags=re.M)     # 区切り線
    t = re.sub(r"!\[(?:[^\[\]]|\[[^\[\]]*\])*\]\([^)]*\)", "", t)   # 画像(文字の中に [ ] があってもよい)
    t = re.sub(r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\([^)]*\)", r"\1", t)  # リンク
    t = t.replace("\uff3b", "[").replace("\uff3d", "]")  # 全角の角かっこ。サーバーが半角にしてタグとして扱う
    t = re.sub(r"^(\s*(?:[-*+]|\d+[.)])\s+)\[[ xX]\](?=\s|$)[ \t]*", r"\1", t, flags=re.M)  # チェックボックス
    t = re.sub(r"https?://[^\s)>」、。]+", "", t)
    t = re.sub(r"<[^>\n]+>", "", t)
    t = re.sub(r"^\s*(#{1,6}|>|[-*+]|\d+[.)])\s+", "", t, flags=re.M)
    t = re.sub(r"\*\*|__|`|(?<!\w)\*|\*(?!\w)", "", t)
    t = strip_brackets(t)
    # 絵文字は Irodori-TTS では演技指示として働くため除く
    t = re.sub("[\U0001F000-\U0001FAFF\u2190-\u21FF\u2600-\u27BF\uFE0F\u200D]", "", t)
    lines = [re.sub(r"\s+", " ", s).strip() for s in t.splitlines()]
    text = "\n".join(s for s in lines if re.search(r"\w", s))
    # 文字数が増えるので、maxChars・分割・語尾の判定はこの後の文で行う
    return apply_readings(text, readings) if readings is not None else text


def to_chunks(text, max_chars):
    """1文ずつに分ける。ごく短い文だけは隣の文とまとめる。"""
    sentences = []
    for line in text.splitlines():
        line = re.sub(r"[:\uff1a]$", "。", line)
        if line[-1] not in "。!?\uff01\uff1f":
            line += "。"
        sentences += [s.strip() for s in re.findall(r"[^。!?\uff01\uff1f]*[。!?\uff01\uff1f]+", line) if s.strip()]
    chunks, total = [], 0
    for s in sentences:
        if chunks and total + len(s) > max_chars:
            chunks.append("続きは画面で確認してください。")
            break
        total += len(s)
        if chunks and (len(chunks[-1]) <= SHORT or len(s) <= SHORT):
            chunks[-1] += s
        else:
            chunks.append(s)
    return chunks


# 合成音声は語尾の余韻の途中で終わることがある。ダミーの末尾を足すと、本文の後に
# 長い無音を挟んでから余計な声が出るので、その無音で切って本文を最後まで残す。
DUMMY_TAIL = "\n……。\n、。"
SHORT = 6  # これ以下の短い文で終わるときは、本文ごと切る恐れがあるのでダミーを使わない


def ends_short(text):
    return len(re.split(r"(?<=[。!?\uff01\uff1f])(?=.)", text)[-1].strip()) <= SHORT


def finish_audio(audio, rate, has_dummy):
    import numpy as np

    n = rate // 100  # 10ms
    frames = audio[:len(audio) // n * n].reshape(-1, n).astype(np.float32) / 32768
    level = np.sqrt((frames ** 2).mean(axis=1))
    voiced = np.flatnonzero(level > 0.03)
    if has_dummy and len(voiced):
        # 0.15秒以内の隙間でつないだものを声のまとまりとする
        cuts = np.flatnonzero(np.diff(voiced) > 15)
        starts = np.concatenate([[voiced[0]], voiced[cuts + 1]])
        ends = np.concatenate([voiced[cuts], [voiced[-1]]])
        # 後ろの短いまとまり(ダミーは多くて2つ、各0.6秒以下、合わせて1.4秒未満)が、0.4秒以上の無音を挟んで
        # 続くなら、それがダミー。長い文ほどダミー前の無音が短く、0.65秒以上では取りこぼした。
        # 本文の文末が間を挟んで短い語に分かれても削らないよう、まとまりの数と長さを絞る
        head = None
        for j in range(len(starts) - 1, 0, -1):
            if ends[j] - starts[j] > 60 or ends[-1] - starts[j] >= 140 or len(starts) - j > 2:
                break
            if starts[j] - ends[j - 1] >= 40:
                head = j
        if head is not None:
            audio = audio[:(ends[head - 1] + 30) * n].copy()
    fade = min(rate // 50, len(audio))
    audio = audio.copy()
    audio[-fade:] = (audio[-fade:] * np.linspace(1, 0, fade)).astype(np.int16)
    # 再生デバイスの遅延で最後が切れないよう、無音を足す
    return np.concatenate([audio, np.zeros(rate // 4, np.int16)])


def apply_volume(audio, volume):
    """音量は無音判定のあと、再生の直前に掛ける。範囲は 0〜1。"""
    import numpy as np

    try:
        volume = min(max(float(volume), 0.0), 1.0)
    except (TypeError, ValueError):
        volume = 1.0
    if volume == 1.0:
        return audio
    return (audio.astype(np.float32) * volume).astype(np.int16)


MAX_SYNTH_SPEED = 1.5  # これを超えると長い文で言葉が省かれるため、超えた分は再生前の時間伸縮で補う
MAX_GAP = 0.3  # 文中のこれより長い無音は、この長さに縮める(秒)


def shorten_gaps(audio, rate):
    """文中の長い無音を MAX_GAP 秒に縮める。残す前後の余裕は、語尾の子音や息の音を削らないため。"""
    import numpy as np

    n = rate // 100  # 10ms
    k = len(audio) // n
    level = np.sqrt(((audio[:k * n].reshape(-1, n).astype(np.float32) / 32768) ** 2).mean(axis=1))
    quiet = np.concatenate([[False], level < 0.02, [False]])
    edges = np.flatnonzero(np.diff(quiet.astype(np.int8)))
    keep, pos = [], 0
    limit = int(MAX_GAP * 100)
    for a, b in zip(edges[::2], edges[1::2]):  # a から b の手前までが無音
        if a == 0 or b == k or b - a <= limit:  # 先頭と末尾は触らない
            continue
        head = limit // 2
        keep.append(audio[pos * n:(a + head) * n])
        pos = b - (limit - head)
    keep.append(audio[pos * n:])
    if len(keep) == 1:
        return audio
    out = keep[0].astype(np.float32)
    fade = n  # 継ぎ目は10msでつなぐ。残すのは無音なので音は変わらない
    ramp = np.linspace(0, 1, fade, dtype=np.float32)
    for seg in keep[1:]:
        seg = seg.astype(np.float32)
        out[-fade:] = out[-fade:] * (1 - ramp) + seg[:fade] * ramp
        out = np.concatenate([out, seg[fade:]])
    return out.astype(np.int16)


def stretch(audio, rate, factor):
    """声の高さを変えずに factor 倍の速さにする(WSOLA)。"""
    import numpy as np

    if factor <= 1.001 or len(audio) < rate // 5:
        return audio
    x = audio.astype(np.float32)
    size = rate * 40 // 1000 // 2 * 2         # 窓 40ms
    hop = size // 2                            # 出力の送り
    step = hop * factor                        # 入力の送り
    tol = rate * 10 // 1000                    # 位置を探す範囲 ±10ms
    d = 4                                      # 探索は間引いた波形で行う
    xd = x[::d]
    window = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(size) / size)).astype(np.float32)
    count = int((len(x) - size - tol) / step) + 1
    if count < 2:
        return audio
    y = np.zeros(hop * (count - 1) + size, np.float32)
    prev = 0
    for k in range(count):
        nominal = int(round(k * step))
        if k == 0:
            start = 0
        else:
            target = xd[(prev + hop) // d:(prev + hop + hop) // d]   # 前の窓の続き
            lo = max(nominal - tol, 0)
            seg = xd[lo // d:(nominal + tol + hop) // d + 1]
            if len(seg) < len(target) + 1 or len(target) == 0:
                start = min(nominal, len(x) - size)
            else:
                corr = np.correlate(seg, target, "valid")
                energy = np.concatenate([[0], np.cumsum(seg * seg)])
                energy = energy[len(target):len(target) + len(corr)] - energy[:len(corr)]
                start = min(lo + int(np.argmax(corr / np.sqrt(energy + 1e-6))) * d, len(x) - size)
        y[k * hop:k * hop + size] += x[start:start + size] * window
        prev = start
    return np.clip(y, -32768, 32767).astype(np.int16)


def prepare(data, has_dummy, cfg):
    """合成した WAV を、再生できる音声にする。語尾の判定は伸縮の前、音量は最後。"""
    import numpy as np

    with wave.open(io.BytesIO(data)) as w:
        rate = w.getframerate()
        audio = np.frombuffer(w.readframes(w.getnframes()), np.int16)[::w.getnchannels()]
    audio = shorten_gaps(finish_audio(audio, rate, has_dummy), rate)
    audio = stretch(audio, rate, cfg["speed"] / min(cfg["speed"], MAX_SYNTH_SPEED))
    return apply_volume(audio, cfg.get("volume", 1.0)), rate


def synthesize(text, cfg):
    use_dummy = cfg.get("trimTail", True) and not ends_short(text)
    body = {"model": "irodori-tts", "voice": cfg["voice"], "input": text + (DUMMY_TAIL if use_dummy else ""),
            "response_format": "wav", "speed": min(cfg["speed"], MAX_SYNTH_SPEED)}
    if cfg.get("numSteps"):  # 省略するとサーバー側の既定(モデルごとに違う)を使う
        body["irodori"] = {"num_steps": cfg["numSteps"]}
    req = urllib.request.Request(cfg["ttsUrl"], json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


class FileLock:
    """プロセスをまたぐ短い排他。持ったまま終わっても OS が解放する。"""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.f = open(self.path, "a+b")
        for _ in range(250):
            try:
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                time.sleep(0.02)
        self.f.close()
        raise TimeoutError(f"{self.path.name} のロックを取れません")

    def __exit__(self, *exc):
        try:
            self.f.seek(0)
            msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.f.close()


def pid_alive(pid):
    h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(h)
    return bool(ok) and code.value == 259  # STILL_ACTIVE


STALE_TICKET = 600  # 札がこれ以上古ければ、持ち主が止まったものとして捨てる(秒)


def take_ticket(state):
    """順番待ちの札を作る。PROGRESS_LOCK を持った状態で呼ぶ(番号が呼ばれた順になる)。"""
    state["seq"] = state.get("seq", 0) + 1
    QUEUE.mkdir(exist_ok=True)
    ticket = QUEUE / f"{state['seq']:010d}-{os.getpid()}"
    ticket.write_text("")
    return ticket


def clear_queue():
    for p in QUEUE.glob("*"):
        p.unlink(missing_ok=True)


def wait_turn(ticket):
    """自分の札が先頭になるまで待つ。札が消された(止められた)ら False。"""
    while True:
        names = sorted(p.name for p in QUEUE.glob("*"))
        if ticket.name not in names:
            return False
        for n in names:
            if n == ticket.name:
                return True
            p = QUEUE / n
            try:
                dead = not pid_alive(int(n.split("-")[1])) or time.time() - p.stat().st_mtime > STALE_TICKET
            except (OSError, ValueError):
                dead = True
            if not dead:
                break  # 前の人がまだ読んでいる
            p.unlink(missing_ok=True)
        time.sleep(0.1)


def load_progress():
    try:
        data = json.loads(PROGRESS.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"seq": 0, "sessions": {}}


def save_progress(state):
    now = time.time()
    state["sessions"] = {k: v for k, v in state["sessions"].items() if now - v.get("t", 0) < 3 * 86400}
    tmp = PROGRESS.with_name(PROGRESS.name + ".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, PROGRESS)


def text_key(text):
    return hashlib.sha1(re.sub(r"\s+", " ", text).strip().encode("utf-8")).hexdigest()[:16]


TAIL = 512 * 1024  # 末尾だけ見て目的の行を探す


def read_tail(path):
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(size - TAIL, 0))
        return f.read(), max(size - TAIL, 0)


def wait_written(path, tool_id):
    """フックが走る時点では、そのツール呼び出しの行がまだ書かれていないことがある。書かれるまで少し待つ。"""
    for _ in range(30):
        try:
            if tool_id.encode() in read_tail(path)[0]:
                return True
        except OSError:
            pass
        time.sleep(0.1)
    return False


def group_start(path, tool_id):
    """記録に状態がないとき、読み始める位置。このツール呼び出しを含む返答の先頭(その前のテキストから読む)。"""
    data, base = read_tail(path)
    lines, pos = [], base
    for raw in data.splitlines(keepends=True):
        lines.append((pos, raw))
        pos += len(raw)
    if base:
        lines = lines[1:]  # 先頭は途中で切れている
    for i, (_, raw) in enumerate(lines):
        if tool_id.encode() in raw:
            try:
                mid = json.loads(raw).get("message", {}).get("id")
            except ValueError:
                mid = None
            while i > 0 and mid:
                try:
                    prev = json.loads(lines[i - 1][1]).get("message", {}).get("id")
                except ValueError:
                    break
                if prev != mid:
                    break
                i -= 1
            return lines[i][0]
    return pos  # 見つからなければ、今から先だけ


def main_texts(data):
    """記録の行から、メインのアシスタントが書いたテキストだけを取り出す(thinking、ツール、サブエージェント、ユーザー発言は除く)。"""
    out = []
    for raw in data.splitlines():
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        m = d.get("message")
        if d.get("type") != "assistant" or d.get("isSidechain") or not isinstance(m, dict) or m.get("model") == "<synthetic>":
            continue
        for b in m.get("content") if isinstance(m.get("content"), list) else []:
            if isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip():
                out.append(b["text"])
    return out


def claim_progress(event):
    """まだ読んでいない途中のテキストを取り出し、読んだことにして順番待ちの札を作る。なければ (None, None)。"""
    path, sid = event.get("transcript_path"), event.get("session_id") or ""
    if not path or not sid:
        return None, None
    wait_written(path, event.get("tool_use_id") or "")
    with FileLock(PROGRESS_LOCK):
        state = load_progress()
        s = state["sessions"].setdefault(sid, {"spoken": []})
        size = os.stat(path).st_size
        pos = s.get("pos")
        if pos is None or pos > size:
            pos = group_start(path, event.get("tool_use_id") or "")
        with open(path, "rb") as f:
            f.seek(pos)
            data = f.read()
        end = data.rfind(b"\n") + 1  # 書きかけの行は次に回す
        texts = main_texts(data[:end].decode("utf-8", "replace"))
        s["pos"], s["t"] = pos + end, time.time()
        ticket = None
        if texts:
            s["spoken"] = (s.get("spoken", []) + [text_key(t) for t in texts])[-50:]
            ticket = take_ticket(state)
        save_progress(state)
    return ("\n".join(texts), ticket) if texts else (None, None)


def start_turn(event):
    """発言の送信。この時点までの記録は読んだことにして、読み上げ済みの一覧を空にする。"""
    path, sid = event.get("transcript_path"), event.get("session_id") or ""
    if not path or not sid:
        return
    with FileLock(PROGRESS_LOCK):
        state = load_progress()
        state["sessions"][sid] = {"spoken": [], "pos": os.stat(path).st_size, "t": time.time()}
        save_progress(state)


def claim_final(event, text):
    """最終返答。途中で読み上げ済みなら (False, None)、読むなら札を作る。"""
    sid = event.get("session_id") or ""
    with FileLock(PROGRESS_LOCK):
        state = load_progress()
        s = state["sessions"].setdefault(sid, {})
        done = text_key(event.get("last_assistant_message") or "") in s.get("spoken", [])
        s["spoken"], s["t"] = [], time.time()
        ticket = None if done else take_ticket(state)
        save_progress(state)
    return (not done), ticket


def speak(text, cfg, ticket=None):
    """ticket があるときは、前の読み上げが終わるのを待ってから読む(止めない)。ないときは今までどおり、読み上げ中のものを止めて読む。"""
    try:
        # 声で止めている間は読まない。札や記録の更新は済んでいるので、戻ったときに古い分が読まれることはない
        if speak_paused():
            return
        import sounddevice as sd

        if ticket is not None and not wait_turn(ticket):
            return
        if speak_paused():  # 順番待ちの間に止められた
            return
        speak_now(text, cfg, sd, ticket)
    finally:
        if ticket is not None:
            ticket.unlink(missing_ok=True)


def speak_now(text, cfg, sd, ticket):
    if ticket is not None and not ticket.exists():
        return  # 待っている間に止められた。止めた側が書いた CURRENT を上書きしない
    my_id = uuid.uuid4().hex
    CURRENT.write_text(my_id)
    if ticket is not None and not ticket.exists():
        return
    vk = KEYS[cfg["pushToTalkKey"]]
    stop = threading.Event()
    ready = queue.Queue()

    def produce():
        try:
            for chunk in to_chunks(text, cfg["maxChars"]):
                if stop.is_set():
                    return
                data = synthesize(chunk, cfg)
                # 伸縮などの処理は、前の文を再生している間に済ませる
                ready.put(prepare(data, cfg.get("trimTail", True) and not ends_short(chunk), cfg))
        except Exception as e:
            log(f"読み上げ失敗: {e!r}")
            winsound.MessageBeep(winsound.MB_ICONHAND)
        finally:
            ready.put(None)

    def interrupted():
        try:
            if is_down(vk):
                if ticket is not None:
                    clear_queue()  # キーで止めるときは、順番待ちの分も止める
                return True
            return CURRENT.read_text() != my_id
        except OSError:
            return False  # 書き換え中。次の確認で判定する

    threading.Thread(target=produce, daemon=True).start()
    while True:
        try:
            item = ready.get(timeout=0.05)
        except queue.Empty:
            if interrupted():
                break
            continue
        if item is None:
            break
        audio, rate = item
        sd.play(audio, rate)
        while sd.get_stream().active:
            PLAYING.touch()
            if interrupted():
                sd.stop()
                stop.set()
                return
            time.sleep(0.03)
    stop.set()


def norm_prompt(s):
    return re.sub(r"\s+", " ", s if isinstance(s, str) else "").strip()


VOICE_FRESH = 60        # 自動送信のとき、印がこの秒数以内なら声とみなす(文も一致すること)
VOICE_FRESH_EDIT = 600  # 自動送信しないときは、送る前に直すことがあるので、文が違ってもこの秒数以内なら声とみなす
TURN_KEEP = 86400


def match_voice_mark(prompt, target, now):
    """送られた文が、listen.py の印と合えば True(印は1回で消す)。TURNS_LOCK を持った状態で呼ぶ。
    prompt が文字列でないとき(Copilot のイベントに文がない場合)は、時刻だけで判定する。"""
    try:
        mark = json.loads(VOICE_MARK.read_text(encoding="utf-8"))
        age = now - float(mark["t"])
        if mark.get("target") != target:
            return False  # 別の入力先の印は触らない
        if age < -5 or age > VOICE_FRESH_EDIT:
            VOICE_MARK.unlink(missing_ok=True)  # 古い印は捨てる
            return False
        if mark.get("autoSend") is False:
            ok = True
        else:
            ok = age <= VOICE_FRESH and (not isinstance(prompt, str) or norm_prompt(prompt) == norm_prompt(mark.get("text")))
        if ok:
            VOICE_MARK.unlink(missing_ok=True)
        return ok
    except (OSError, ValueError, KeyError, TypeError):
        return False


def event_session(event):
    return event.get("session_id") or event.get("sessionId") or ""


def record_turn(event, sid, target="claude"):
    """発言の送信を、声か文字かで記録する。設定の値によらず毎回記録する(ターンの途中で設定を変えても効くように)。"""
    if not sid:
        return
    now = time.time()
    with FileLock(TURNS_LOCK):
        typed = not match_voice_mark(event.get("prompt"), target, now)
        try:
            turns = json.loads(TURNS.read_text(encoding="utf-8"))
            if not isinstance(turns, dict):
                turns = {}
        except (OSError, ValueError):
            turns = {}
        turns = {k: v for k, v in turns.items() if isinstance(v, dict) and now - v.get("t", 0) < TURN_KEEP}
        turns[sid] = {"typed": typed, "t": now}
        tmp = TURNS.with_name(TURNS.name + ".tmp")
        tmp.write_text(json.dumps(turns), encoding="utf-8")
        os.replace(tmp, TURNS)


def skip_typed(cfg, sid):
    """speakTyped が false で、このセッションの今のターンが文字で送られたなら True。記録がない・読めないときは読む。"""
    if cfg.get("speakTyped") is not False or not sid:
        return False
    try:
        return json.loads(TURNS.read_text(encoding="utf-8"))[sid]["typed"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def progress_on(cfg):
    return cfg.get("speak") is True and cfg.get("speakProgress") is True


def main():
    event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if not entrypoint_ok():
        return
    name = event.get("hook_event_name")
    if name == "UserPromptSubmit":
        CURRENT.write_text("")
        clear_queue()  # 順番待ちの分も捨てる
        CURRENT.write_text("")
        try:
            if progress_on(load_config()):
                start_turn(event)
        except Exception as e:
            log(f"speak.py エラー(記録の初期化): {e!r}")
        try:
            record_turn(event, event.get("session_id") or "")
        except Exception as e:
            log(f"speak.py エラー(声か文字かの判定): {e!r}")
        return
    cfg = load_config()
    if skip_typed(cfg, event.get("session_id") or ""):
        return
    if name == "PreToolUse":
        if event.get("agent_id") or not progress_on(cfg):  # サブエージェントの呼び出しは読まない
            return
        raw, ticket = claim_progress(event)
        text = to_speech(raw or "", load_readings())
        if not text:
            if ticket:
                ticket.unlink(missing_ok=True)
            return
        speak(text, cfg, ticket)
        return
    text = to_speech(event.get("last_assistant_message") or "", load_readings())
    if not (cfg["speak"] and text):
        return
    if progress_on(cfg):
        todo, ticket = claim_final(event, text)
        if todo:
            speak(text, cfg, ticket)
    else:
        speak(text, cfg)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"speak.py エラー: {e!r}")
