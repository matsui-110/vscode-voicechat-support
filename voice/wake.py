"""呼びかけ(ウェイクワード)の照合と、名前の検証。listen.py と settings_app.py の両方が使う。

重い import をしない純粋な関数だけを置く。宛先は claude と copilot の2つ。
config.json に新しい項目がなくても動くよう、既定値はこのファイルの DEFAULTS だけに置く。
"""
import re
import unicodedata

DEFAULTS = {
    "wakeName": "クロード君",
    "wakeWords": [
        "(?:蔵|[くクぐグプブ])?[ろロ][ーうウ]?[どドとト人]\\s*(?:くん|君|クン|クーン)",
        "(?:蔵人|九郎)(?:くん|君)",
        "Claude\\s*(?:くん|君|クン|クーン)",
    ],
    "notWakeWords": ["黒田", "くろだ", "クロダ", "くらと", "クラト"],
    "wakePrompt": "クロード君、お願いします。",
    "wakeHeard": [],
    "claudeWake": True,
    "copilotWake": True,
    "copilotWakeName": "コパイロット君",
    "copilotWakeWords": [
        # 先頭の「コ」は必須(「パイロット君」は飛行士の話とみなす)。「コパイロット君は…」「…が…」「…という…」「…とは…」は
        # Copilot についての話とみなして除く(「はい」「はじめて」「早く」「がんばって」などは通す)。「君」が「く」だけに欠けた文末は通す
        "[コゴポ]パイロ[ッっ]?[トド]\\s*(?:(?:くん|君|クン|クーン)(?!ん?\\s*(?:という|とは|は(?!い|じ|や|ず)|が(?!ん)))|[くク]\\s*$)",
    ],
    "copilotWakeHeard": [],
}

# 宛先ごとの config の項目名。not はその宛先の呼びかけに似た別の名前(なければ None)
TARGETS = {
    "claude": {"label": "Claude", "name": "wakeName", "words": "wakeWords", "heard": "wakeHeard", "not": "notWakeWords",
               "on": "claudeWake", "guard": True, "talk_about": False},
    # guard: 名前の直後の code / コード / 英字を除く先読み。Copilot は「コパイロット君、コード…」を通すため付けない。
    # talk_about: 名前を文字どおりに照合するときも、敬称の直後が「は」「が」「という」「とは」なら話題とみなして除く
    "copilot": {"label": "Copilot", "name": "copilotWakeName", "words": "copilotWakeWords",
                "heard": "copilotWakeHeard", "not": None, "on": "copilotWake", "guard": False, "talk_about": True},
}
WAKE_KEYS = ("wakeName", "wakeHeard", "claudeWake", "copilotWake", "copilotWakeName", "copilotWakeHeard")

DEFAULT_REPLY = "はい、なんでしょう。"  # 名前だけ呼ばれたときの返事。config.json に項目がなければこれ(空文字なら「ピッ」)

NAME_MIN, NAME_MAX = 3, 20
HEARD_MIN, HEARD_MAX, HEARD_COUNT = 2, 30, 20
HEARD_VOICE_MIN = 3  # 声で登録するときの最小。短い一般語の誤登録を防ぐ

HONORIFIC = r"(?:くん|君|クン|クーン|くーん)"
EXTRA_HON = r"(?:くん|君|クン|クーン|くーん|さん(?!ぽ)|サン|ちゃん|チャン|様|さま|サマ)"  # 標準でない名前に付く敬称
PREFIX =(r"[\s、。]*(?:(?:ねえ|ねぇ|ね|ヘイ|へい|hey|ok|オッケー|オーケー)[\s、,]*)?")
TALK_ABOUT = r"(?!ん?\s*(?:という|とは|は(?!い|じ|や|ず)|が(?!ん)))"
PUNCT_TAIL = r"[\s、。,.!?\uff01\uff1f]*"
BAD_NAME = re.compile(r"[\[\]<>\uff3b\uff3d\uff1c\uff1e]")


class WakeError(ValueError):
    """設定として受け付けられない値。メッセージは画面にそのまま出す。"""


def setting(cfg, key):
    """config の値。なければ既定値。"""
    return cfg[key] if key in cfg else DEFAULTS[key]


def target_ids(cfg):
    """有効な宛先。wakeWord が false なら空。"""
    if not cfg.get("wakeWord", True):
        return []
    return [t for t, spec in TARGETS.items() if spec["on"] is None or setting(cfg, spec["on"])]


def label(cfg, tid):
    return setting(cfg, TARGETS[tid]["name"])


# ---------------- 文字どおりの照合 ----------------

def _kana_class(c):
    """ひらがなとカタカナを同じものとして扱う文字クラス(1文字ずつの変換なので長さは変わらない)。"""
    o = ord(c)
    if 0x3041 <= o <= 0x3096:
        return f"[{c}{chr(o + 0x60)}]"
    if 0x30A1 <= o <= 0x30F6:
        return f"[{chr(o - 0x60)}{c}]"
    return re.escape(c)


_VOWEL_ROWS = {
    "あ": "ぁあかがさざただなはばぱまゃやらゎわ",
    "い": "ぃいきぎしじちぢにひびぴみり",
    "う": "ぅうくぐすずつづぬふぶぷむゅゆるゔ",
    "え": "ぇえけげせぜてでねへべぺめれ",
    "お": "ぉおこごそぞとどのほぼぽもょよろを",
}
_VOWEL_OF = {c: v for v, cs in _VOWEL_ROWS.items() for c in cs}
STRETCH = "ー〜~"  # 伸ばす音の表記(NFKC で ～ は ~ になる)


def _vowel_class(c):
    """直前のかなの母音(ひらがな・カタカナ)の文字クラス。かなでなければ None。"""
    o = ord(c)
    if 0x30A1 <= o <= 0x30F6:
        c = chr(o - 0x60)
    v = _VOWEL_OF.get(c)
    return None if v is None else _kana_class(v)


def split_honorific(name):
    """名前を (敬称を除いた部分, 敬称の有無) に分ける。"""
    name = unicodedata.normalize("NFKC", name).strip()
    m = re.search(r"(?:くん|クン|クーン|くーん|君)$", name)
    if m and len(name) > len(m.group()):
        return name[:m.start()], True
    return name, False


def _chars(text):
    return [c for c in unicodedata.normalize("NFKC", text) if not (c.isspace() or c == "・")]


def literal_pattern(name, loose=False, talk_about=False, bare_talk=False):
    """名前そのものを文字どおりに照合する正規表現。かな・大文字小文字・敬称の表記・途中の空白と「・」の違いを吸収する。
    loose なら敬称を任意にする(ゲートと本認識が別モデルのとき、本認識で敬称が落ちた場合のため)。
    bare_talk なら、敬称のない名前の直後にも話題の先読みを付ける(標準でない名前用)。"""
    base, has_hon = split_honorific(name)
    chars = _chars(base)
    if not chars:
        return None
    standard = name.strip() in (DEFAULTS["wakeName"], DEFAULTS["copilotWakeName"])  # 標準名は今までの照合のまま
    parts = []
    for i, c in enumerate(chars):
        v = _vowel_class(chars[i - 1]) if i else None
        if c == "ー":
            # 名前の「ー」は、ー・母音のかな・母音+ー・〜・省略のどれでも当たる(「じゃあービス」「ジャビス」)
            if i and chars[i - 1] == "ー":
                continue
            parts.append(f"(?:{v}*[{STRETCH}]*)" if v else f"[{STRETCH}]*")
            continue
        piece = _kana_class(c)
        nxt = chars[i + 1] if i + 1 < len(chars) else None
        mine = _vowel_class(c)
        if mine and nxt and nxt != "ー" and not standard:
            # 名前に「ー」がない位置でも、かなの直後の「ー」1つ(母音が重なる形も)は許す。名前の途中だけで、語頭・語尾には付けない
            piece += f"(?:{mine}?[{STRETCH}])?"
        parts.append(piece)
    body = r"[\s・]*".join(parts)
    if not has_hon:
        # 敬称がないと、直後に語が続く形(「じゃあビスケット」)と区別できないので、カタカナ・英字の語尾には同じ種類の文字が続くものを除く
        last = chars[-1]
        guard = r"(?![ァ-ヺー])" if "\u30a1" <= last <= "\u30fc" else r"(?![a-z])" if last.isascii() and last.isalpha() else ""
        if not bare_talk:
            return body + guard
        # 名前の直後の敬称(「ジャービス君」「ジャービスさん」)も名前の一部として含める。直後が話題(「君は…」)なら照合しない。
        # 区切り(「ジャービス、さんぽ」)をはさんだ語は敬称とみなさない
        return (body + guard + rf"(?:[\s・]*{EXTRA_HON}{TALK_ABOUT}|(?![\s・]*{EXTRA_HON}){TALK_ABOUT})")
    return body + r"[\s・]*" + HONORIFIC + ("?" if loose else (TALK_ABOUT if talk_about else ""))


def norm_phrase(text):
    """登録した表記の重複を見つけるための正規化。"""
    t = "".join(c for c in _chars(text) if c not in STRETCH).lower()  # 伸ばす音は同じ表記とみなす
    return "".join(chr(ord(c) + 0x60) if 0x3041 <= ord(c) <= 0x3096 else c for c in t)


def words_for(cfg, tid):
    """その宛先の呼びかけとみなす正規表現のリスト(config の表記 + 名前 + 登録した表記)。"""
    spec = TARGETS[tid]
    out = []
    for w in setting(cfg, spec["words"]) or []:
        if isinstance(w, str) and w:
            try:
                re.compile(w)
            except re.error:
                continue
            out.append(w)
    # 標準でない名前では、どちらの宛先でも「…は」「…が」「…という」「…とは」を名前についての話とみなして除く
    custom = not is_default_name(cfg, tid)
    for phrase in [setting(cfg, spec["name"])] + list(setting(cfg, spec["heard"]) or []):
        if isinstance(phrase, str):
            p = literal_pattern(phrase, talk_about=spec["talk_about"] or custom, bare_talk=custom)
            if p and p not in out:
                out.append(p)
    return out


def is_default_name(cfg, tid):
    """宛先の名前が標準のままか。"""
    key = TARGETS[tid]["name"]
    return str(setting(cfg, key)).strip() == DEFAULTS[key]


def mentions_claude(name):
    """名前に「クロード」(かな・カナ)か claude を含むか。"""
    t = unicodedata.normalize("NFKC", str(name)).lower()
    t = "".join(chr(ord(c) + 0x60) if 0x3041 <= ord(c) <= 0x3096 else c for c in t)
    return "クロード" in t or "claude" in t


def code_guard(cfg, tid):
    """名前の直後の code / コード を除くか。「クロードコード」の誤反応対策なので、Claude 側の名前にクロード/claude を含むときだけ。"""
    return TARGETS[tid]["guard"] and mentions_claude(setting(cfg, TARGETS[tid]["name"]))


def _match(text, words, guard=True, code=True):
    """guard は名前の直後の英字を除く先読み。code は、さらに直後の code / コード も除く(「クロードコード」の誤反応対策)。"""
    if not words:
        return None
    names = "|".join(words)  # 表記の揺れをまとめるため、正規表現で書かれている
    after = (r"(?![a-z]|\s*(?:code|コード))" if code else r"(?![a-z])") if guard else ""
    return re.match(rf"{PREFIX}(?P<call>{names}){after}{PUNCT_TAIL}", text, re.I)


def split_wake_word(text, words, code=True):
    """呼びかけで始まっていれば続きの文を、そうでなければ None を返す。"""
    m = _match(text, words, code=code)
    return text[m.end():].strip() if m else None


def _find(text, cfg, tids):
    best = None
    for tid in tids:
        m = _match(text, words_for(cfg, tid), TARGETS[tid]["guard"], code_guard(cfg, tid))
        if m and (best is None or m.end("call") - m.start("call") > best[0]):
            best = (m.end("call") - m.start("call"), tid, m)
    return None if best is None else (best[1], text[best[2].end():].strip())


def find_call(text, cfg):
    """呼びかけで始まっていれば (宛先, 続きの文)。両方に当たれば長く一致したほう。なければ None。"""
    return _find(text, cfg, target_ids(cfg))


# 読み上げの一時停止・再開の言い方。発話の全体がこれと一致するときだけ命令とする
# (「読み上げを止める機能を作って」のような普通の依頼を、命令と取り違えないため)
_YOMI = r"(?:読み?[上あ]げ|よみあげ|ヨミアゲ)(?:を|は)?"
_POLITE = r"(?:ください|下さい|くれ|お願い(?:します|いたします)?|ね|よ|ちょうだい)*"
SPEAK_PAUSE_RE = re.compile(
    rf"(?:{_YOMI}(?:止めて|とめて|止めろ|やめて|停止(?:して)?|ストップ(?:して)?|オフ(?:にして)?|切って|中止(?:して)?)"
    rf"|静かにして|しずかにして|黙って|だまって){_POLITE}")
SPEAK_RESUME_RE = re.compile(
    rf"(?:{_YOMI}(?:再開(?:して)?|オン(?:にして)?|始めて|はじめて|戻して)|(?:また|もう一度)(?:読んで|読み上げて)){_POLITE}")


def speak_command(text):
    """発話の全体が読み上げの命令なら "pause" か "resume"。そうでなければ None。前後の句読点・空白は無視する。"""
    t = unicodedata.normalize("NFKC", clean_spoken(text or ""))
    if SPEAK_PAUSE_RE.fullmatch(t):
        return "pause"
    if SPEAK_RESUME_RE.fullmatch(t):
        return "resume"
    return None


def route_manual(text, cfg):
    """キーを押して話した文の入力先を決める。通常は Claude Code。「コパイロット君、〇〇」で始まっていれば、呼びかけを除いて Copilot。"""
    if "copilot" in target_ids(cfg):
        found = _find(text, cfg, ["copilot"])
        if found:
            return found
    return "claude", text


def strip_call(text, cfg, target=None):
    """高精度モデルの結果から呼びかけを除く。(宛先, 続きの文)。呼びかけが見当たらなければ誤反応とみなし None。
    target は、判定のモデルが呼びかけと見た宛先。本認識で敬称が落ちたときは、この宛先の名前で緩く照合する。"""
    tids = []
    for tid in target_ids(cfg):
        nots = TARGETS[tid]["not"] and setting(cfg, TARGETS[tid]["not"])
        # 呼びかけとよく似た別の名前で始まる文には反応しない
        if nots and re.match(rf"[\s、。]*(?:{'|'.join(map(re.escape, nots))})", text):
            continue
        tids.append(tid)
    found = _find(text, cfg, tids)
    if found:
        return found
    for tid in ([target] if target in tids else tids):  # 「君」が落ちたり「Code」になったりした場合
        standard = is_default_name(cfg, tid)
        if tid == "claude" and standard:
            pat = r"[クグ]ロード|claude|cloud"
        else:
            pat = literal_pattern(label(cfg, tid), loose=True)
            if pat is None:
                continue
            pat = re.sub(re.escape(HONORIFIC) + r"\?$", "", pat)  # 敬称は下で任意にする
        # 続きの「コード」を削らないよう、名前にクロード/claude を含まない標準でない名前では、code の読み飛ばしを外す
        hon = ("君|くん|クン" if standard else EXTRA_HON[3:-1]) + ("|code|コード" if standard or mentions_claude(label(cfg, tid)) else "")
        if standard:
            tail = rf"\s*(?:{hon})?"
        else:  # 話題(「…は」など)を素通りさせない。敬称があればその直後を、なければ名前の直後を調べる
            tail = rf"(?:\s*(?:{hon}){TALK_ABOUT}|(?!\s*(?:{hon})){TALK_ABOUT})"
        m = re.match(rf"^.{{0,4}}?(?:{pat}){tail}{PUNCT_TAIL}", text, re.I)
        if m:
            return tid, text[m.end():].strip()
    return None


def judge(gate_text, cfg, main_text=None):
    """WakeListener.handle の、続きを待っていないときの判定。戻り値は (種類, 宛先, 続きの文, 判定に使った文)。
    種類: call(続きの文を送る)/ wait(名前だけ。続きを待つ)/ none(反応しない)。
    gate_text は呼びかけの判定に使うモデルの結果。main_text は、本認識の結果を返す関数(別モデルのときだけ渡す。名前が見つかったときに呼ぶ)。"""
    found = find_call(gate_text, cfg)
    if found is None:
        return "none", None, "", gate_text
    target, rest = found
    if not rest:
        return "wait", target, "", gate_text
    text = gate_text if main_text is None else main_text()
    found = strip_call(text, cfg, target)  # 同じモデルでも通す。「黒田君」など、本番が捨てる文はここで外れる
    if found is None:
        return "none", None, "", text
    target, rest = found
    if text and not rest:  # もう一度呼びかけただけ
        return "wait", target, "", text
    if not rest:
        return "none", None, "", text
    return "call", target, rest, text


# ---------------- 名前の検証と、名前を変えたときの config ----------------

def clean_name(name):
    if not isinstance(name, str):
        raise WakeError("名前は文字で入れてください")
    name = name.strip()
    if not NAME_MIN <= len(name) <= NAME_MAX:
        raise WakeError(f"名前は{NAME_MIN}〜{NAME_MAX}文字にしてください")
    if any(unicodedata.category(c).startswith("C") for c in name) or BAD_NAME.search(name):
        raise WakeError("名前に改行・制御文字と [ ] < > は使えません")
    base, _ = split_honorific(name)
    if not any(c.isalnum() for c in name) or not any(c.isalnum() for c in base):
        raise WakeError("名前には文字を入れてください(記号だけは使えません)")
    return name


def has_honorific(text):
    return split_honorific(text)[1]


def clean_heard(items, name, minimum=HEARD_MIN):
    """登録した表記の一覧を検証して、重複を除いて返す。"""
    if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
        raise WakeError("登録した表記の形が違います")
    out, seen = [], {norm_phrase(name)}
    need_hon = has_honorific(name)
    for raw in items:
        t = raw.strip()
        if not minimum <= len(t) <= HEARD_MAX:
            raise WakeError(f"登録する表記は{minimum}〜{HEARD_MAX}文字にしてください: {t}")
        if any(unicodedata.category(c).startswith("C") for c in t) or BAD_NAME.search(t):
            raise WakeError("登録する表記に改行・制御文字と [ ] < > は使えません")
        if not any(c.isalnum() for c in t):
            raise WakeError(f"記号だけの表記は登録できません: {t}")
        if need_hon and not has_honorific(t):
            raise WakeError(f"「{name}」の呼びかけには「君」などの敬称が要ります: {t}")
        n = norm_phrase(t)
        if n not in seen:
            seen.add(n)
            out.append(t)
    if len(out) > HEARD_COUNT:
        raise WakeError(f"登録できる表記は{HEARD_COUNT}件までです")
    return out


def conflicts(cfg):
    """2つの宛先のどちらかに決まらない名前・表記があれば、メッセージを返す。なければ None。"""
    tids = target_ids(cfg)
    words = {t: words_for(cfg, t) for t in tids}
    for a in tids:
        spec = TARGETS[a]
        for phrase in [setting(cfg, spec["name"])] + list(setting(cfg, spec["heard"]) or []):
            for b in tids:
                if a != b and isinstance(phrase, str) and _match(phrase, words[b], TARGETS[b]["guard"], code_guard(cfg, b)):
                    return (f"「{phrase}」({TARGETS[a]['label']})は、{TARGETS[b]['label']}の呼びかけにも当たります。"
                            "どちら宛てか決まらないので、違う名前にしてください")
    return None


def derived(tid, name):
    """名前を変えたときに、合わせて書く config の項目。既定の名前なら既定値、別の名前なら空にして名前そのものだけで照合する。"""
    spec = TARGETS[tid]
    default = name.strip() == DEFAULTS[spec["name"]]
    out = {spec["words"]: list(DEFAULTS[spec["words"]]) if default else []}
    if spec["not"]:
        out[spec["not"]] = list(DEFAULTS[spec["not"]]) if default else []
    if tid == "claude":
        out["wakePrompt"] = DEFAULTS["wakePrompt"] if default else f"{name.strip()}、お願いします。"
    return out


def apply_changes(current, upd):
    """画面から来た変更(upd)を検証し、同時に書く値を足して返す。
    検証は、送られた値と今の config を合わせた結果に対して行う。不正なら WakeError。
    今の config に手で書いた変な値があっても、触っていない宛先の検証でほかの保存を止めない。"""
    merged = {**current, **upd}
    out = dict(upd)
    if "claudeWake" in upd and not isinstance(upd["claudeWake"], bool):
        raise WakeError("Claude の呼びかけは、オンかオフで指定してください")
    if "copilotWake" in upd and not isinstance(upd["copilotWake"], bool):
        raise WakeError("Copilot の呼びかけは、オンかオフで指定してください")
    for tid, spec in TARGETS.items():
        nk, hk = spec["name"], spec["heard"]
        if nk not in upd and hk not in upd:
            continue
        name = clean_name(setting(merged, nk))
        out[nk] = merged[nk] = name
        if name != str(setting(current, nk)).strip():
            for k, v in derived(tid, name).items():
                out[k] = merged[k] = v
            if hk not in upd:  # 前の名前で反応し続けないように
                out[hk] = merged[hk] = []
        if hk in upd or hk in out:
            out[hk] = merged[hk] = clean_heard(setting(merged, hk), name)
    bad = conflicts(merged)
    if bad:
        raise WakeError(bad)
    return out


def clean_spoken(text):
    """認識した文から、句読点と空白を除く。"""
    return "".join(c for c in text if not unicodedata.category(c)[0] in "PZSC")


def check_register(cfg, tid, text):
    """声で聞き取った text を、tid の表記として登録してよいか。
    戻り値は {"status", "text", "reacts", "message"}。status: add / already / dup / empty / short / long / nohon / other。"""
    text = clean_spoken(text)
    found = find_call(text, cfg)
    reacts = found[0] if found and not found[1] else None  # 続きの文がない = それだけで呼びかけになる
    res = {"text": text, "reacts": reacts}
    spec = TARGETS[tid]
    other = next(t for t in TARGETS if t != tid)
    if not text:
        return {**res, "status": "empty", "message": "聞き取れませんでした。もう一度、名前だけを言ってください"}
    if reacts == tid:
        return {**res, "status": "already", "message": f"「{text}」と聞き取れました。今の名前のままで反応するので、登録はいりません"}
    if reacts == other:
        return {**res, "status": "other",
                "message": f"「{text}」は、{TARGETS[other]['label']}の呼びかけとして聞こえました。そちらと紛らわしいので登録しません"}
    if len(text) < HEARD_VOICE_MIN:
        return {**res, "status": "short", "message": f"「{text}」は短すぎて登録できません。短いと誤って反応しやすいため、名前を最後まで言ってください"}
    if len(text) > HEARD_MAX:
        return {**res, "status": "long", "message": f"「{text}」は長すぎます。名前だけを言ってください"}
    name = setting(cfg, spec["name"])
    if has_honorific(name) and not has_honorific(text):
        return {**res, "status": "nohon", "message": f"「{text}」と聞こえましたが、敬称(君など)が聞き取れませんでした。「{name}」と、最後まで言ってください"}
    if norm_phrase(text) in {norm_phrase(x) for x in setting(cfg, spec["heard"])}:
        return {**res, "status": "dup", "message": f"「{text}」はすでに登録してあります。別の聞こえ方のときだけ、足せます"}
    probe = {**cfg, spec["heard"]: list(setting(cfg, spec["heard"])) + [text]}
    bad = conflicts(probe)
    if bad:
        return {**res, "status": "other", "message": bad}
    if len(setting(cfg, spec["heard"])) >= HEARD_COUNT:
        return {**res, "status": "long", "message": f"登録できる表記は{HEARD_COUNT}件までです。不要なものを消してください"}
    return {**res, "status": "add", "message": f"「{text}」を登録します"}


def gate_prompt(cfg):
    """Whisper を呼びかけの判定に使うときのヒント文。有効なら Copilot の名前も含める。"""
    prompt = setting(cfg, "wakePrompt")
    if "copilot" in target_ids(cfg):
        prompt += f"{label(cfg, 'copilot')}、お願いします。"
    return prompt


# ---------------- keybindings.json ----------------

def strip_jsonc(text):
    """JSONC のコメントと末尾のカンマを除く。"""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            while i < n and text[i] not in "\r\n":
                i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(c)
            i += 1
    return re.sub(r",(\s*[\]}])", r"\1", "".join(out))


def _chord(key):
    parts = [p for p in str(key).lower().replace(" ", "").split("+") if p]
    return tuple(sorted(parts[:-1])) + tuple(parts[-1:])


def key_is_bound(text, key):
    """keybindings.json の本文に、key の有効な割り当てがあるか。コメントアウトや「-」で外したものは数えない。"""
    import json
    data = json.loads(strip_jsonc(text.lstrip("\ufeff")))
    if not isinstance(data, list):
        raise ValueError("配列ではありません")
    want, bound = _chord(key), False
    for e in data:
        if isinstance(e, dict) and _chord(e.get("key", "")) == want and isinstance(e.get("command"), str) and e["command"]:
            bound = not e["command"].startswith("-")
    return bound
