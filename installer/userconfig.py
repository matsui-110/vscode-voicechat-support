"""ユーザー設定への追記・削除(標準ライブラリのみ)。install.ps1 / uninstall.ps1 から呼ばれる。

hooks-add     : ~/.claude/settings.json に、導入先の voice/start.py と voice/speak.py を呼ぶフックを足す
hooks-remove  : 導入先を指すフックだけを消す
copilot-add   : ~/.copilot/hooks/vscode-voice-chat.json(Copilot Chat のフック)を、導入先のパスで作る
copilot-remove: そのファイルを、導入先の voice/copilot_hook.py を指すときだけ消す
copilot-remove-legacy: 旧名(vscalude-voice.json)のフックを消す(旧版から移すとき、二重に読み上げないため)
voice-migrate : voice/config.json の "voice": "claude" を "default" に直す(声のIDの改名)
key-add       : keybindings.json に Ctrl+Alt+Shift+F12 と F11 の割り当てを足す(JSONC のまま、コメントを保つ)
key-remove    : 自分が足した割り当て(目印のコメント付き)だけを消す
speak         : voice/config.json の "speak" を書き換える(行だけ置換して、他の書式を保つ)

終了コード  0: 成功(変更なしを含む)  2: 何も書かずに中止(JSON が壊れているなど)  3: 書けないので手で足してもらう
変更前に、同じ場所へ日時付きのバックアップを作る。
"""
import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

MARK = "vscode-voice-chat"
LEGACY_MARK = "vscalude-voice"  # 旧名。旧版が足したものを見分けて、置き換え・削除するために残す
KEY_COMMENT = f"// {MARK}(音声入力)が、Claude Code のチャット欄へ移動するために使う"
COPILOT_COMMENT = f"// {MARK}(音声入力)が、Copilot Chat の入力欄へ移動するために使う"
COPILOT_OPEN = "workbench.action.chat.open"


def is_claude_focus(entry):
    try:
        cmds = entry["args"]["commands"]
        return (entry["command"] == "runCommands" and len(cmds) == 1
                and cmds[0]["command"] == "claude-vscode.focus")
    except (KeyError, TypeError, IndexError):
        return False


def is_copilot_open(entry):
    return entry.get("command") == COPILOT_OPEN and "args" not in entry


# 足すキー割り当て。key は小文字・空白なしの形。lines は、目印のコメントの下に書く本体
KEYS = [
    {"key": "ctrl+alt+shift+f12", "comment": KEY_COMMENT, "ours": is_claude_focus,
     "legacy_comment": KEY_COMMENT.replace(MARK, LEGACY_MARK),
     "lines": ["{", '    "key": "ctrl+alt+shift+f12",', '    "command": "runCommands",',
               '    "args": { "commands": [{ "command": "claude-vscode.focus", "args": "keyboardOnly" }] }', "}"],
     "foreign": "(Claude Code のチャット欄へ移る割り当てではありません。音声入力の文字がチャット欄に入らない"
                "ことがあります。必要なら手で変更してください)"},
    {"key": "ctrl+alt+shift+f11", "comment": COPILOT_COMMENT, "ours": is_copilot_open,
     "legacy_comment": COPILOT_COMMENT.replace(MARK, LEGACY_MARK),
     "lines": ["{", '    "key": "ctrl+alt+shift+f11",', f'    "command": "{COPILOT_OPEN}"', "}"],
     "foreign": "(Copilot Chat の入力欄へ移る割り当て(workbench.action.chat.open)ではありません。"
                "「コパイロット君」の音声入力の文字が Copilot Chat の入力欄に入らないことがあります。必要なら手で変更してください)"},
]
HOOK_FILE = re.compile(r"[/\\]voice[/\\](start|speak)\.py$", re.I)
# 導入先の名前を変えていない他の場所(旧名の導入先も含む)
OTHER_INSTALL = re.compile(r"(?:vscalude-voice|vscode-voice-chat)[/\\]voice[/\\](start|speak)\.py$", re.I)


class Stop(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def backup(path):
    if path.exists():
        dest = path.with_name(f"{path.name}.{MARK}-backup-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, dest)
        print(f"バックアップ: {dest}")


def read_text(path):
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    return raw.decode("utf-8-sig"), bom


def write_text(path, text, bom):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))


def norm(p):
    return str(p).replace("\\", "/").rstrip("/").lower()


# ---- Claude Code の settings.json ----

def hook_specs(install_dir):
    d = str(install_dir).replace("\\", "/").rstrip("/")
    py = f"{d}/.venv/Scripts/pythonw.exe"

    def hook(script, **extra):
        return {"type": "command", "command": py, "args": [f"{d}/voice/{script}"], "async": True, **extra}

    return {
        "SessionStart": [hook("start.py")],
        "UserPromptSubmit": [hook("speak.py"), hook("start.py")],
        "PreToolUse": [hook("speak.py")],
        "Stop": [hook("speak.py", timeout=300)],
    }


def hook_script(h):
    """フックが呼ぶ voice/start.py か speak.py のパス。なければ None。"""
    if not isinstance(h, dict):
        return None
    for v in list(h.get("args") or []) + [h.get("command")]:
        if isinstance(v, str) and HOOK_FILE.search(v.strip().strip('"').replace("\\", "/")):
            return v.strip().strip('"').replace("\\", "/")
    return None


def load_settings(path):
    if not path.exists():
        return {}, False, True
    text, bom = read_text(path)
    if not text.strip():
        return {}, bom, True
    try:
        data = json.loads(text)
    except ValueError as e:
        raise Stop(2, f"{path} が JSON として読めません({e})。何も書き換えていません。直してからやり直してください。")
    if not isinstance(data, dict):
        raise Stop(2, f"{path} の最上位がオブジェクトではありません。何も書き換えていません。")
    if "hooks" in data and not isinstance(data["hooks"], dict):
        raise Stop(2, f"{path} の hooks がオブジェクトではありません。何も書き換えていません。")
    return data, bom, text.endswith("\n")


def save_settings(path, data, bom, newline):
    backup(path)
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + ("\n" if newline else ""), bom)


def hooks_add(path, install_dir):
    data, bom, newline = load_settings(path)
    mine = norm(Path(install_dir) / "voice")
    hooks = data.setdefault("hooks", {})
    changed, replaced = False, []
    for event, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                continue
            keep = []
            for h in g["hooks"]:
                script = hook_script(h)
                if script and not norm(script).startswith(mine + "/") and OTHER_INSTALL.search(script):
                    replaced.append(script)  # 別の場所(旧名を含む)の音声チャット。二重に読み上げないよう置き換える
                    changed = True
                else:
                    keep.append(h)
            g["hooks"] = keep
        hooks[event] = [g for g in groups if not (isinstance(g, dict) and g.get("hooks") == [] and "matcher" not in g)]
    for event, wanted in hook_specs(install_dir).items():
        groups = hooks.setdefault(event, [])
        have = [h for g in groups if isinstance(g, dict) and isinstance(g.get("hooks"), list) for h in g["hooks"]]
        missing = [h for h in wanted if h not in have]
        if missing:
            groups.append({"hooks": missing})
            changed = True
    for event in [e for e, g in hooks.items() if g == []]:
        del hooks[event]
    for script in sorted(set(replaced)):
        print(f"別の場所を指すフックを置き換えました: {script}")
    if changed:
        save_settings(path, data, bom, newline)
        print(f"フックを設定しました: {path}")
    else:
        print(f"フックは設定済みです: {path}")


def hooks_remove(path, install_dir):
    if not path.exists():
        print("settings.json がないので、フックの削除は不要です。")
        return
    data, bom, newline = load_settings(path)
    mine = norm(Path(install_dir) / "voice")
    hooks = data.get("hooks") or {}
    changed = False
    for event, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                keep = [h for h in g["hooks"] if not ((s := hook_script(h)) and norm(s).startswith(mine + "/"))]
                if len(keep) != len(g["hooks"]):
                    g["hooks"], changed = keep, True
        left = [g for g in groups if not (isinstance(g, dict) and g.get("hooks") == [] and "matcher" not in g)]
        if len(left) != len(groups):
            hooks[event] = left
        if not left:
            del hooks[event]
    if changed and not hooks:
        del data["hooks"]
    if changed:
        save_settings(path, data, bom, newline)
        print(f"フックを削除しました: {path}")
    else:
        print("削除するフックはありませんでした。")


# ---- keybindings.json(JSONC) ----

def scan(text):
    """コメントと末尾のカンマを同じ長さの空白に置き換えた文字列を返す(位置を変えない)。"""
    out, i, n = list(text), 0, len(text)
    pending = None  # 直前の、まだ末尾かどうか分からないカンマの位置
    while i < n:
        c = text[i]
        if c == '"':
            if pending is not None:
                pending = None
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if text.startswith("//", i):
            while i < n and text[i] not in "\r\n":
                out[i] = " "
                i += 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            for j in range(i, end):
                if text[j] not in "\r\n":
                    out[j] = " "
            i = end
            continue
        if c == ",":
            pending = i
        elif not c.isspace():
            if pending is not None and c in "}]":
                out[pending] = " "
            pending = None
        i += 1
    return "".join(out)


def elements(clean):
    """最上位の配列の要素の(開始, 終了)の位置。配列でなければ None。"""
    s = clean.lstrip()
    if not s.startswith("["):
        return None
    i, n, depth, start, found = clean.index("["), len(clean), 0, None, []
    while i < n:
        c = clean[i]
        if c == '"':
            i += 1
            while i < n and clean[i] != '"':
                i += 2 if clean[i] == "\\" else 1
        elif c in "[{":
            depth += 1
            if depth == 2 and start is None:
                start = i
        elif c in "]}":
            depth -= 1
            if depth == 1 and c == "}" and start is not None:
                found.append((start, i + 1))
                start = None
            if depth == 0:
                return found
        elif depth == 1 and not c.isspace() and c != ",":
            start = i if start is None else start  # 数値などの要素
        i += 1
    return None


def manual_note(path):
    print(f"keybindings.json を安全に書き換えられませんでした({path})。")
    print("VS Code の「ユーザー設定のキーボード ショートカット (JSON)」を開き、配列の中に次を足してください(すでにあるキーは不要です)。")
    print(",\n".join(entry_text(spec, "    ", "\n") for spec in KEYS))


def entry_text(spec, indent, nl):
    return nl.join(indent + line for line in [spec["comment"]] + spec["lines"])


def parse_text(text):
    """(位置の対応を保った整形版, 要素の位置, 要素)。読めなければ Stop(3)。"""
    clean = scan(text)
    try:
        data = json.loads(clean)
        spans = elements(clean)
    except ValueError:
        raise Stop(3, "keybindings.json を JSON として解釈できません。")
    if not isinstance(data, list) or spans is None or len(spans) != len(data):
        raise Stop(3, "keybindings.json の形が想定と違います。")
    return clean, spans, data


def has_key(data, spec):
    return [e for e in data if isinstance(e, dict) and str(e.get("key", "")).replace(" ", "").lower() == spec["key"]]


def append_entry(text, spec):
    """text の配列の最後に、spec の割り当てを足した文字列を返す。足した結果が想定どおりか確かめる。"""
    clean, spans, data = parse_text(text)
    nl = "\r\n" if "\r\n" in text else "\n"
    close = clean.rindex("]")
    if spans:
        last_end = spans[-1][1]
        line_start = text.rfind("\n", 0, spans[-1][0]) + 1
        head = text[line_start:spans[-1][0]]
        indent = head if not head.strip() else "    "
        gap = clean[last_end:close]
        if gap.lstrip().startswith(","):  # すでに末尾のカンマがある。その後ろに足す
            pos, comma = last_end + gap.index(",") + 1, ""
        else:
            pos, comma = last_end, ","
        new = text[:pos] + comma + nl + entry_text(spec, indent, nl) + text[pos:]
    else:
        open_ = clean.index("[") + 1
        new = text[:open_] + nl + entry_text(spec, "    ", nl) + text[open_:]
    # 書く前に、結果が解釈できて、足した1件だけが増えていることを確かめる
    try:
        after = json.loads(scan(new))
    except ValueError:
        raise Stop(3, "追記した結果が JSON として読めなくなるため、書きませんでした。")
    if len(after) != len(data) + 1 or after[:-1] != data or not spec["ours"](after[-1]):
        raise Stop(3, "追記した結果が想定と違うため、書きませんでした。")
    return new


def key_add(path):
    if not path.exists() and not path.parent.exists():
        raise Stop(3, "VS Code のユーザー設定フォルダが見つかりません。")
    if not path.exists() or not path.read_bytes().strip():
        nl = "\r\n"
        body = ("," + nl).join(entry_text(spec, "    ", nl) for spec in KEYS)
        write_text(path, "[" + nl + body + nl + "]" + nl, False)
        print(f"キー割り当てを追加しました: {path}")
        return
    text, bom = read_text(path)
    new, added = text, False
    for spec in KEYS:  # 旧名の目印のコメントは、新しい名前のものに書き換える(割り当て本体はそのまま)
        if spec["legacy_comment"] in new:
            new, added = new.replace(spec["legacy_comment"], spec["comment"]), True
            print(f"{spec['key']}: 旧名の目印のコメントを新しい名前に書き換えました。")
    for spec in KEYS:
        data = parse_text(new)[2]
        found = has_key(data, spec)
        if found:
            print(f"{spec['key']} にはすでに割り当てがあるので、触りませんでした。")
            if not any(spec["ours"](e) for e in found):
                print("  " + spec["foreign"])
            continue
        new, added = append_entry(new, spec), True
    if added:
        backup(path)
        write_text(path, new, bom)
        print(f"キー割り当てを追加しました: {path}")


def remove_entry(text, spec):
    """自分が足した割り当て(目印のコメント付き)を消した文字列。なければ None。"""
    clean, spans, data = parse_text(text)
    for (a, b), e in zip(spans, data):
        if isinstance(e, dict) and spec["ours"](e) and str(e.get("key", "")).replace(" ", "").lower() == spec["key"]:
            marks = "|".join(re.escape(c) for c in (spec["comment"], spec["legacy_comment"]))
            m = re.search(r"[ \t]*(?:" + marks + r")[ \t]*\r?\n[ \t]*$", text[:a])
            if not m:
                print(f"{spec['key']}: 目印のコメントがないので、自分が足した割り当てではないとみなして残しました。")
                return None
            end = b + re.match(r"[ \t]*,?[ \t]*(\r?\n)?", text[b:]).end()
            new = text[:m.start()] + text[end:]
            # 先頭の要素を消して直前の行頭が残る場合や、最後の要素を消して前の要素のカンマが余る場合を整える
            try:
                after = json.loads(scan(new))
            except ValueError:
                raise Stop(3, "削除した結果が JSON として読めなくなるため、書きませんでした。")
            if after != [x for x in data if x is not e]:
                raise Stop(3, "削除した結果が想定と違うため、書きませんでした。")
            return new
    return None


def key_remove(path):
    if not path.exists():
        print("keybindings.json がないので、キー割り当ての削除は不要です。")
        return
    text, bom = read_text(path)
    parse_text(text)
    new = text
    for spec in KEYS:
        result = remove_entry(new, spec)
        if result is not None:
            new = result
    if new != text:
        backup(path)
        write_text(path, new, bom)
        print(f"キー割り当てを削除しました: {path}")
    else:
        print("自分が足したキー割り当ては見つかりませんでした。")


# ---- Copilot Chat のフック(~/.copilot/hooks/vscode-voice-chat.json) ----

def copilot_spec(install_dir):
    d = Path(install_dir)
    q = lambda p: "'" + str(p).replace("'", "''") + "'"  # PowerShell の単一引用符の中の ' は '' にする
    cmd = f"& {q(d / '.venv' / 'Scripts' / 'python.exe')} {q(d / 'voice' / 'copilot_hook.py')}"
    hook = {"type": "command", "command": cmd, "timeout": 30}
    return {"version": 1, "hooks": {"SessionStart": [dict(hook)], "UserPromptSubmit": [dict(hook)], "Stop": [dict(hook)]}}


def copilot_points_here(data, install_dir):
    target = "'" + norm(Path(install_dir) / "voice" / "copilot_hook.py") + "'"
    try:
        return any(target in norm(h["command"]).replace("''", "'")
                   for groups in data["hooks"].values() for h in groups if isinstance(h.get("command"), str))
    except (KeyError, TypeError, AttributeError):
        return False


def read_json_or_none(path):
    try:
        return json.loads(read_text(path)[0])
    except ValueError:
        return None


def copilot_add(path, install_dir):
    spec = copilot_spec(install_dir)
    if path.exists():
        if read_json_or_none(path) == spec:
            print(f"Copilot Chat のフックは設定済みです: {path}")
            return
        backup(path)  # 名前が .json で終わらないので、Copilot には読まれない
    write_text(path, json.dumps(spec, indent=2, ensure_ascii=False) + "\n", False)
    print(f"Copilot Chat のフックを設定しました: {path}")


def copilot_remove(path, install_dir):
    if not path.exists():
        print("Copilot Chat のフックはないので、削除は不要です。")
        return
    data = read_json_or_none(path)
    if not copilot_points_here(data, install_dir):
        print(f"Copilot Chat のフックは、この導入先を指していないので残しました: {path}")
        return
    if data != copilot_spec(install_dir):
        backup(path)
    path.unlink()
    print(f"Copilot Chat のフックを削除しました: {path}")


def copilot_remove_legacy(path):
    """旧名のフックファイルを消す。中身が音声チャットの copilot_hook.py を指すときだけ(別の物は消さない)。"""
    if not path.exists():
        print("旧名の Copilot Chat のフックはありません。")
        return
    data = read_json_or_none(path)
    try:
        cmds = [h["command"] for groups in data["hooks"].values() for h in groups if isinstance(h.get("command"), str)]
    except (KeyError, TypeError, AttributeError):
        cmds = []
    if not any(re.search(r"voice[/\\]copilot_hook\.py", c.replace("''", "'"), re.I) for c in cmds):
        print(f"旧名のファイルですが、音声チャットのフックではないので残しました: {path}")
        return
    backup(path)
    path.unlink()
    print(f"旧名の Copilot Chat のフックを削除しました: {path}")


# ---- voice/config.json の speak ----

def set_speak(path, value):
    text, bom = read_text(path)
    new, n = re.subn(r'("speak"\s*:\s*)(true|false)', r"\g<1>" + value, text, count=1)
    if n != 1:
        raise Stop(2, f"{path} に speak の項目が見つかりません。")
    if new != text:
        write_text(path, new, bom)
    print(f"speak を {value} にしました。")


def migrate_voice(path):
    """声のIDを claude から default に改名した。旧い config.json の値を、その行だけ置換して直す。"""
    text, bom = read_text(path)
    new, n = re.subn(r'("voice"\s*:\s*)"claude"', r'\g<1>"default"', text, count=1)
    if n:
        write_text(path, new, bom)
        print('voice を "claude" から "default" に直しました。')
    else:
        print("voice の直しは不要です。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["hooks-add", "hooks-remove", "copilot-add", "copilot-remove", "key-add", "key-remove", "speak", "copilot-remove-legacy", "voice-migrate"])
    ap.add_argument("--settings")
    ap.add_argument("--file")
    ap.add_argument("--install-dir")
    ap.add_argument("--value", choices=["true", "false"])
    a = ap.parse_args()
    try:
        if a.cmd == "hooks-add":
            hooks_add(Path(a.settings), a.install_dir)
        elif a.cmd == "hooks-remove":
            hooks_remove(Path(a.settings), a.install_dir)
        elif a.cmd == "copilot-add":
            copilot_add(Path(a.file), a.install_dir)
        elif a.cmd == "copilot-remove":
            copilot_remove(Path(a.file), a.install_dir)
        elif a.cmd == "copilot-remove-legacy":
            copilot_remove_legacy(Path(a.file))
        elif a.cmd == "voice-migrate":
            migrate_voice(Path(a.file))
        elif a.cmd == "key-add":
            key_add(Path(a.file))
        elif a.cmd == "key-remove":
            key_remove(Path(a.file))
        else:
            set_speak(Path(a.file), a.value)
    except Stop as e:
        print(str(e))
        if e.code == 3 and a.cmd == "key-add":
            manual_note(Path(a.file))
        sys.exit(e.code)


if __name__ == "__main__":
    main()
