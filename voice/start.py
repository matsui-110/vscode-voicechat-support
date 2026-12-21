"""音声チャットの起動管理。Claude Code のフック(SessionStart / UserPromptSubmit)から呼ばれる。

引数なし  : 管理プロセスがいなければ切り離して起動し、すぐ終わる(標準出力には何も出さない)
--stop    : 管理プロセスと、その子(listen.py と読み上げサーバー)を止める
--run     : 管理プロセス本体(内部用)
--test F  : 試験用。F(JSON)で子・ミューテックス名・間隔などを差し替える
"""
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

from common import HERE, entrypoint_ok, load_config, log

ROOT = HERE.parent
MANAGER_MUTEX = "vscalude-voice-manager"
LISTEN_MUTEX = "vscalude-voice-listen"  # listen.py が二重起動を防ぐのに使う名前
TTS_PORT = 8088
# 読み上げだけに効く項目。これだけが変わったときは listen.py を再起動しない
SPEAK_KEYS = {"speak", "speakProgress", "speakTyped", "ttsUrl", "voice", "speed", "volume", "numSteps", "ttsHighPerformance", "trimTail", "maxChars", "speakPauseMinutes"}

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
H = wintypes.HANDLE
kernel32.OpenMutexW.restype = H
kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = H
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CloseHandle.argtypes = [H]
kernel32.CreateJobObjectW.restype = H
kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
kernel32.SetInformationJobObject.argtypes = [H, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
kernel32.AssignProcessToJobObject.argtypes = [H, H]
kernel32.GetCurrentProcess.restype = H
kernel32.OpenProcess.restype = H
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.TerminateProcess.argtypes = [H, wintypes.UINT]
kernel32.QueryFullProcessImageNameW.argtypes = [H, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.CreateToolhelp32Snapshot.restype = H
kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]


class ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


kernel32.Process32FirstW.argtypes = [H, ctypes.POINTER(ProcessEntry)]
kernel32.Process32NextW.argtypes = [H, ctypes.POINTER(ProcessEntry)]


def mutex_exists(name):
    h = kernel32.OpenMutexW(0x00100000, False, name)  # SYNCHRONIZE
    if h:
        kernel32.CloseHandle(h)
        return True
    return False


def process_names():
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    names = set()
    if not snap or snap == H(-1).value:
        return names
    entry = ProcessEntry()
    entry.dwSize = ctypes.sizeof(ProcessEntry)
    ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
    while ok:
        names.add(entry.szExeFile.lower())
        ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    kernel32.CloseHandle(snap)
    return names


def process_parents():
    """全プロセスの {pid: 親pid}。"""
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    table = {}
    if not snap or snap == H(-1).value:
        return table
    entry = ProcessEntry()
    entry.dwSize = ctypes.sizeof(ProcessEntry)
    ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
    while ok:
        table[entry.th32ProcessID] = entry.th32ParentProcessID
        ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    kernel32.CloseHandle(snap)
    return table


def descendants(pid):
    table = process_parents()
    found, todo = [], [pid]
    while todo:
        cur = todo.pop()
        for p, parent in table.items():
            if parent == cur and p not in found and p != pid:
                found.append(p)
                todo.append(p)
    return found


class PowerThrottlingState(ctypes.Structure):
    _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]


kernel32.SetProcessInformation.argtypes = [H, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]


def set_power_throttling(pid, off):
    """プロセスの電力調整(EcoQoS)を、切る(off=True)か、システムの既定に戻す。失敗すれば OSError を投げる。"""
    h = kernel32.OpenProcess(0x0200, False, pid)  # PROCESS_SET_INFORMATION
    if not h:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # ProcessPowerThrottling=4。切るときは EXECUTION_SPEED(1) と IGNORE_TIMER_RESOLUTION(4) を、調整しない(StateMask=0)に固定する。
        # 既定に戻すときは ControlMask=0 で、プロセスの指定を外してシステムに任せる
        st = PowerThrottlingState(1, (0x1 | 0x4) if off else 0, 0)
        if not kernel32.SetProcessInformation(h, 4, ctypes.byref(st), ctypes.sizeof(st)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(h)


def image_name(pid):
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    buf = ctypes.create_unicode_buffer(1024)
    size = wintypes.DWORD(1024)
    ok = kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
    kernel32.CloseHandle(h)
    return Path(buf.value).name.lower() if ok else ""


def kill_pid(pid):
    h = kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
    if h:
        kernel32.TerminateProcess(h, 1)
        kernel32.CloseHandle(h)


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def settings(test_file):
    """本番の設定。試験では JSON で差し替える。"""
    py = ROOT / ".venv" / "Scripts" / "python.exe"
    srv = ROOT / "tts-server" / "server"
    s = {
        "mutex": MANAGER_MUTEX,
        "pidfile": str(HERE / ".manager.pid"),
        "manager_log": None,
        "config": str(HERE / "config.json"),
        "code_image": "code.exe",
        "absent_seconds": 30,
        "retry_seconds": 30,     # 子が終わってから再起動するまでの最短間隔
        "retry_max_seconds": 300,
        "busy_poll_seconds": 10,  # 別の所で動いているときの確認間隔
        "children": [
            {"name": "listen", "cmd": [str(py), str(HERE / "listen.py")], "cwd": str(ROOT), "env": {},
             "log": str(HERE / "listen.log"), "busy_mutex": LISTEN_MUTEX, "watch": [str(HERE / "listen.py"), str(HERE / "wake.py")],
             "config_restart": True},
        ],
    }
    # 配布版で読み上げを入れなかった場合は、サーバーの環境がない。入れないと起動に失敗し続ける
    srv_py = srv / ".venv" / "Scripts" / "python.exe"
    if srv_py.exists():
        # IRODORI_SDPA_CUDNN=0 は、文の長さが変わるたびの cuDNN の計算準備をやめさせる。サーバーの .env に書いても
        # 設定オブジェクトに読まれるだけで os.environ に入らず、ライブラリに届かないので、ここで渡す
        env = {"HF_HOME": str(ROOT / "tts-server" / "hf"), "PYTHONUTF8": "1", "IRODORI_SDPA_CUDNN": "0"}
        # 配布版(インストーラーがモデルを取得した印がある)は、起動のたびに main を確認して版が動かないよう、
        # キャッシュだけを使う。印がない環境(開発元)は、キャッシュがなくても起動できるよう、今までどおり
        if (ROOT / ".install" / "tts-models.done").exists():
            env["HF_HUB_OFFLINE"] = "1"
        s["children"].append(
            {"name": "tts-server", "cmd": [str(srv_py), "-m", "irodori_openai_tts"],
             "cwd": str(srv), "env": env,
             "log": str(HERE / "tts-server.log"), "busy_port": TTS_PORT, "watch": [], "config_restart": False,
             "unthrottle": True})
    if test_file:
        s.update(json.loads(Path(test_file).read_text(encoding="utf-8-sig")))
    return s


# ---- 呼び出し側(フック) ----

def launch_manager(test_file):
    exe = Path(sys.executable).with_name("pythonw.exe")
    args = [str(exe), str(Path(__file__).resolve()), "--run"] + (["--test", test_file] if test_file else [])
    # 呼び出し元(claude.exe や VS Code)のジョブに入ったままだと、それが終わると管理プロセスも終わる。
    # CREATE_BREAKAWAY_FROM_JOB は入れ子のジョブだと成功しても抜けきれないことがあったので、
    # WMI(親がジョブの外)で作らせる。約1秒かかるが、起動するのは管理プロセスがいないときだけ。
    cmd = " ".join(f'"{a}"' for a in args).replace("'", "''")
    ps = ("$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
          f"-Arguments @{{CommandLine='{cmd}'}}; if ($r.ReturnValue -ne 0) {{ exit 1 }}")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps],
                           creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=20)
        if r.returncode == 0:
            return
        log(f"start.py: WMI での起動に失敗しました(コード {r.returncode})。直接起動します")
    except Exception as e:
        log(f"start.py: WMI での起動に失敗しました。直接起動します: {e!r}")
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            subprocess.Popen(args, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            continue


def hook(test_file):
    if sys.stdin and not sys.stdin.isatty():
        try:
            sys.stdin.buffer.read()  # フックの入力は使わない
        except Exception:
            pass
    if not entrypoint_ok():
        return
    if mutex_exists(settings(test_file)["mutex"]):
        return
    launch_manager(test_file)


def stop(test_file):
    s = settings(test_file)
    pidfile = Path(s["pidfile"])
    try:
        pid = int(pidfile.read_text())
    except (OSError, ValueError):
        print("管理プロセスは動いていません。")
        return
    # ミューテックスがなければ管理プロセスはいない。pid が無関係のプロセスに再利用されている恐れがあるので止めない
    if not mutex_exists(s["mutex"]) or image_name(pid) not in ("pythonw.exe", "python.exe"):
        print("管理プロセスは動いていません。")
        pidfile.unlink(missing_ok=True)
        return
    kill_pid(pid)  # 子はジョブに入っているので、一緒に終わる
    for _ in range(50):
        if not mutex_exists(s["mutex"]):
            break
        time.sleep(0.1)
    pidfile.unlink(missing_ok=True)
    print(f"管理プロセス(PID {pid})と子を止めました。次のフックで再び起動します。")


# ---- 管理プロセス ----

class JobObject:
    """作ったジョブに自分を入れると、以後の子は自動で入る。自分が終わるとジョブごと終わる。"""

    def __init__(self):
        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("Basic", Basic), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self.handle = kernel32.CreateJobObjectW(None, None)
        info = Extended()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info))
        ok = ok and kernel32.AssignProcessToJobObject(self.handle, kernel32.GetCurrentProcess())
        self.ok = bool(ok)


class Child:
    def __init__(self, spec):
        self.spec = spec
        self.proc = None
        self.started = 0.0
        self.fails = 0
        self.next_try = 0.0
        self.watch = {p: mtime(p) for p in spec.get("watch", [])}
        self.throttle_done = set()  # 電力調整を切った pid

    def unthrottle(self, mlog, high, force=False):
        """裏方のプロセスは電力調整で遅くなる(合成が約3割)。設定が高速モードのとき、ランチャーと、遅れて現れる子孫の実体の
        電力調整を、起動後60秒だけ切る。force は設定の切り替え直後で、時間に関係なく今いる全員に当てる(切ると既定に戻す)。"""
        if not self.spec.get("unthrottle") or not self.proc or self.proc.poll() is not None:
            return
        if not force and (not high or time.time() - self.started > 60):
            return
        for pid in [self.proc.pid] + descendants(self.proc.pid):
            if pid in self.throttle_done and not force:
                continue
            self.throttle_done.add(pid)
            try:
                set_power_throttling(pid, high)
            except OSError as e:
                mlog(f"start.py: {self.spec['name']} の電力調整を変えられません(PID {pid}): {e!r}")

    def busy(self):
        s = self.spec
        if s.get("busy_mutex") and mutex_exists(s["busy_mutex"]):
            return True
        return bool(s.get("busy_port")) and port_open(s["busy_port"])

    def start(self):
        s = self.spec
        env = dict(os.environ, **s.get("env", {}))
        logfile = open(s["log"], "a", encoding="utf-8")
        logfile.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} 起動 ---\n")
        logfile.flush()
        self.proc = subprocess.Popen(s["cmd"], cwd=s["cwd"], env=env, creationflags=CREATE_NO_WINDOW,
                                     stdin=subprocess.DEVNULL, stdout=logfile, stderr=subprocess.STDOUT)
        logfile.close()
        self.started = time.time()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
        self.proc = None


def mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def listen_part(cfg):
    return {k: v for k, v in cfg.items() if k not in SPEAK_KEYS}


def run(test_file):
    s = settings(test_file)
    def mlog(message):
        if not s["manager_log"]:
            return log(message)
        with open(s["manager_log"], "a", encoding="utf-8") as f:  # 試験用
            f.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    mutex = kernel32.CreateMutexW(None, False, s["mutex"])
    if ctypes.get_last_error() == 183:  # すでに管理プロセスがいる
        return
    Path(s["pidfile"]).write_text(str(os.getpid()))
    job = JobObject()
    if not job.ok:
        mlog(f"start.py: ジョブを作れませんでした。管理プロセスが落ちると子が残ります: {ctypes.get_last_error()}")
    for c in s["children"]:
        Path(c["log"]).write_text("", encoding="utf-8")  # 起動のたびに空にする
    children = [Child(c) for c in s["children"]]

    def read_cfg():
        return json.loads(Path(s["config"]).read_text(encoding="utf-8-sig"))

    try:
        applied = listen_part(read_cfg())
    except Exception:
        applied = None
    def read_high(cfg):
        v = cfg.get("ttsHighPerformance", True)  # 項目がなければ高速モード
        return v if isinstance(v, bool) else None

    try:
        high = read_high(read_cfg())
    except Exception:
        high = None
    high = True if high is None else high  # 読めないときの起動時は、既定どおり高速モード
    cfg_seen, cfg_changed, cfg_pending, cfg_warned = mtime(s["config"]), 0.0, False, False
    absent_since = None
    try:
        while True:
            now = time.time()
            # Code.exe が一つもない状態が続いたら、GPU とマイクを解放して終わる
            if s["code_image"].lower() in process_names():
                absent_since = None
            elif absent_since is None:
                absent_since = now
            elif now - absent_since >= s["absent_seconds"]:
                break
            # 設定の変更。保存が落ち着いてから読み、壊れている間は再試行する
            m = mtime(s["config"])
            if m != cfg_seen:
                cfg_seen, cfg_changed, cfg_pending, cfg_warned = m, now, True, False
            restart_listen = False
            high_changed = False
            if cfg_pending and now - cfg_changed >= 1:
                try:
                    full = read_cfg()
                    new = listen_part(full)
                    cfg_pending = False
                    if applied is not None and new != applied:
                        restart_listen = True
                    applied = new
                    h = read_high(full)
                    if h is not None and h != high:  # 壊れた値のときは今のまま
                        high, high_changed = h, True
                except Exception as e:
                    if not cfg_warned:
                        mlog(f"start.py: config.json が読めないため、直るまで再起動しません: {e!r}")
                        cfg_warned = True
            for c in children:
                for p in c.watch:
                    if mtime(p) != c.watch[p]:
                        c.watch[p] = mtime(p)
                        if c.spec.get("config_restart"):
                            restart_listen = True
            for c in children:
                if c.spec.get("config_restart") and restart_listen:
                    c.stop()
                    c.fails, c.next_try = 0, 0.0
                if c.proc and c.proc.poll() is not None:
                    ran = now - c.started
                    c.fails = c.fails + 1 if ran < 60 else 1
                    delay = min(s["retry_seconds"] * 2 ** (c.fails - 1), s["retry_max_seconds"])
                    mlog(f"start.py: {c.spec['name']} が終了しました(コード {c.proc.returncode}、{ran:.0f}秒後)。"
                         f"{delay:.0f}秒後に再起動します")
                    c.proc, c.next_try = None, now + delay
                if c.proc is None and now >= c.next_try:
                    if c.busy():  # 別の所で動いている。害のないよう待ち、空いたら引き継ぐ
                        c.next_try = now + s["busy_poll_seconds"]
                        c.fails = 0
                        continue
                    try:
                        c.start()
                        c.throttle_done.clear()
                    except Exception as e:
                        mlog(f"start.py: {c.spec['name']} を起動できません: {e!r}")
                        c.fails += 1
                        c.next_try = now + min(s["retry_seconds"] * 2 ** (c.fails - 1), s["retry_max_seconds"])
            for c in children:
                c.unthrottle(mlog, high, force=high_changed)
            time.sleep(1 if not s.get("tick") else s["tick"])
    finally:
        for c in children:
            c.stop()
        Path(s["pidfile"]).unlink(missing_ok=True)
        kernel32.CloseHandle(mutex)


def main():
    argv = sys.argv[1:]
    test_file = argv[argv.index("--test") + 1] if "--test" in argv else None
    try:
        if "--stop" in argv:
            stop(test_file)
        elif "--run" in argv:
            run(test_file)
        else:
            hook(test_file)
    except Exception as e:
        log(f"start.py エラー: {e!r}")


if __name__ == "__main__":
    main()
