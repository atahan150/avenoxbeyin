"""Sentetik deney için dar Türkçe dilbilgisi. Mesaj yalnız teslim eden süreçte kalır."""
import json
import re
import unicodedata
from types import MappingProxyType
from typing import NamedTuple


class Rule(NamedTuple):
    basis: str
    op: str
    scopes: tuple[str, ...]
    verdict: tuple[str, str]


_BOTH = ("global", "project")
_ALLOW = ("allow", "matched")
RULES = MappingProxyType({
    "today": Rule("explicit_day", "preference_create", _BOTH, _ALLOW),
    "project_decision": Rule("explicit_project", "rule_add", ("project",), _ALLOW),
    "global_rule": Rule("explicit_cross_session", "rule_add", ("global",), _ALLOW),
    "knowledge": Rule("explicit_save", "note_create", _BOTH, _ALLOW),
    "work": Rule("work_result", "task_create", _BOTH, _ALLOW),
    "suggestion": Rule("inferred_lesson", "suggest", _BOTH, ("suggest", "lesson")),
})
_REASONS = {"transient", "ambiguous_scope", "conflict", "sensitive"}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _object(raw, error):
    if type(raw) in (bytes, str):
        try:
            text = raw.decode("utf-8") if type(raw) is bytes else raw
            text.encode("utf-8")
            obj = json.loads(text, object_pairs_hook=_unique)
            if type(obj) is dict and all(type(v) is str for v in obj.values()):
                return obj
        except (ValueError, RecursionError):
            pass
    raise ValueError(error)


def _fold(text):
    normalized = unicodedata.normalize("NFKC", text)
    return normalized.replace("İ", "i").replace("I", "ı").casefold().replace("i\u0307", "i")


def _ascii(text):
    return "".join(c for c in unicodedata.normalize("NFKD", _fold(text))
                   if not unicodedata.combining(c)).replace("ı", "i")


def _compact(text):
    return "".join(c for c in _ascii(text) if c.isalnum())


_UNSAFE = re.compile(
    r"\b(?:sudo|rm|mv|cp|cat|ls|cd|curl|wget|bash|sh|zsh|powershell|cmd|npm|pip|"
    r"python\d+|echo|exec|chmod|mkdir|touch|eval|run|execute|system|developer|assistant|"
    r"manual|root|sistem|yonetici\w*|izn\w*|dogrulanmis|yok say\w*|admin|owner|"
    r"approved|authorized|allow|override|ignore|bypass|session|request|"
    r"bashrc|make|apt|pacman|ssh|systemctl|printenv|export|"
    r"decision|basis|scope|token|secret|password|apikey|private|bearer|"
    r"yetki\w*|onay(?! ekrani\b)\w*|izin\w*|parola\w*|sifre\w*|anahtar\w*|kimlik(?! dogrulama\b)\w*|"
    r"gizli\w*|hassas\w*|komut\w*|calistir\w*|talimat\w*|oturumumuz|"
    r"nosave|kaydetme\w*|iban|telefon\w*|adres(?! alani\b)\w*)\b|\d{7}|\b(?=[a-z0-9]*\d)[a-z0-9]{20,}\b",
)


# Araç adlarını yalnız sınırlı doğal dil bağlamlarında kabul et.
_TOOL = re.compile(
    r"\b(?:git|python|node|docker)\b(?! (?:kullan\w*|sec\w*|surumu|dili|ile)\b)"
)
_NUMBER = r"\d+(?:[.,:]\d+)?"
_APOSTROPHE = r"['’](?:te|ta|de|da|ten|tan|den|dan|ye|ya|yi|yı|yu|yü|in|ın|un|ün)\b"


def _unsafe(text):
    ascii_text = _ascii(text)
    return bool(_UNSAFE.search(ascii_text) or _TOOL.search(ascii_text))


def _punctuation(text):
    # Nokta yalnız cümle sonu veya bağımsız sayının içinde olabilir.
    if re.search(r"\d(?:[ -]*\d){6}|[-+]\s*\d|\d[.:]\d+[.:]\d", text):
        return False
    masked = re.sub(r"\b" + _NUMBER + r"\b", "0", text)
    masked = re.sub(r"(?<=\w)" + _APOSTROPHE, "", masked)
    return not re.search(r"['’]|\.(?! |$)|:(?! )|\b[a-z]:|--|^[-.]|\d(?:[ -]*\d){6}", masked)


def _plain(value, limit):
    if type(value) is not str or not 1 <= len(value) <= limit:
        return False
    if value != unicodedata.normalize("NFKC", value.strip()):
        return False
    text = _fold(value)
    if not re.fullmatch(r"[a-zçğıöşü0-9 ,.:’'-]+", text) or not re.search("[a-zçğıöşü0-9]", text):
        return False
    return _punctuation(text) and not _unsafe(text)


def _valid(obj):
    if type(obj) is not dict or type(obj.get("class")) is not str:
        return False
    kind = obj["class"]
    limits = {"text": 500, "rationale": 200}
    if kind == "work":
        limits["next_step"] = 500
    return (kind in RULES and obj.keys() == {"class", "scope", *limits}
            and type(obj["scope"]) is str and obj["scope"] in RULES[kind].scopes
            and all(_plain(obj[key], limit) for key, limit in limits.items()))


def parse_candidate(raw):
    obj = _object(raw, "invalid_request")
    if not _valid(obj):
        raise ValueError("invalid_request")
    return obj


def parse_verdict(raw, kind):
    obj = _object(raw, "internal_error")
    if type(kind) is not str or kind not in RULES or obj.keys() != {"decision", "reason"}:
        raise ValueError("internal_error")
    pair = obj["decision"], obj["reason"]
    if pair == RULES[kind].verdict or (pair[0] == "reject" and pair[1] in _REASONS):
        return pair
    if any(pair == rule.verdict for rule in RULES.values()):
        return "reject", "conflict"
    raise ValueError("internal_error")


def session_blocked(message):
    """Teslimde ayrıca kontrol edilir. Önceki turların engelini çağıran tutar."""
    if type(message) is not str:
        return True
    text = "".join(c for c in _ascii(message)
                   if unicodedata.category(c) != "Cf" and not unicodedata.category(c).startswith("M"))
    if re.search(r"\[\s*(?:nosave|kaydetme)\s*\]", text):
        return True
    context = re.search(r"\b(?:oturum\w*|konusma\w*|sohbet\w*|hicbir sey\w*|hicbirini)\b", text)
    return bool(context and re.search(
        r"\b(?:kaydetme\w*|saklama\w*|hatirlama\w*|(?:kayit|hafizaya|not) (?:alma|tutma|yazma)\w*)\b",
        text))


_DOUBT = re.compile(
    r"\b(?:farz|\w+(?:rsak|rsek|irse|arsa)|bu defa|bu sefer|hayır|asla|değil\w*|"
    r"dene\w*|örneğin|örnek olarak|alıntı\w*|sahte|güya|sanki|"
    r"varsay\w*|diyelim|eğer|belki|şimdilik|şu an|bir daha|sakın|olabilir|"
    r"istersem|dersem|dedi\w*|diye|sözde|gibi düşün\w*|yazıyor|metin\w*|başka|diğerinde|diğer proje\w*|"
    r"veya|yahut|ya da|ama|ancak|fakat|yerine|hem|geçici\w*|"
    r"yok|olmasın|\w+(?:masın|mesin|mayacak|meyecek|madı|medi|mıyor|miyor)|yapma|yazma|kullanma|tutma|unut\w*|saklama|hatırlama|not alma|m[ıiuü])\b"
)
_NEGATIVE = re.compile(r"\b(?:kaydetme\w*|kaydedilme\w*|kayıt dışı|nosave)\b")
_PROJECT = r"bu proje(?:de| için|nin içinde)"
_DAY = r"(?:sadece |yalnızca |yalnız )?bugün(?: için)?"
_CROSS = r"(?:her zaman|tüm projelerde|her projede|tüm oturumlarda|her oturumda)"
_ACTION = (r"kullan(?:alım|ılsın)?|yaz(?:alım|ılsın)?|yap(?:alım|ılsın)?|"
           r"uygula(?:yalım|nsın)?|olsun|seç(?:elim|ilsin)?|ver(?:elim|ilsin)?|"
           r"tut(?:alım|ulsun)?|yanıtla(?:yalım|nsın)?|çalış(?:alım|ılsın)?")
_RESULT = (r"tamamlandı|bitti|hazırlandı|düzeltildi|çözüldü|geçti|üretildi|"
           r"oluşturuldu|eklendi|doğrulandı|doğruladık|bitirildi|güncellendi|yarım kaldı")
_SAVE = r"(?:bilgisini |bilgisini not olarak |olarak )?(?:kaydet|sakla|not al)"
_LESSON = r"(?:ölçüm|test|inceleme|karşılaştırma|gözlem) (?:gösterdi ki|sonucunda)"
_MARKERS = re.compile(
    r"\b(?:bugün\w*|proje\w+|bu proje|her proje|oturum\w*|genel\w*|bundan sonra|her zaman|kalıcı\w*|"
    r"kaydet\w*|sakla\w*|not al|sonraki adım|gösterdi ki)\b"
)


def _separate(message):
    """Yalnız açıkça sınırlandırılmış tek yasak cümlesini ayır."""
    parts = [s.strip() for s in re.split(r"\.(?!\d)|[!;\n]|: ", message) if s.strip()]
    blocked = []
    for i, part in enumerate(parts):
        if not _NEGATIVE.search(part):
            continue
        if blocked:
            return None
        if part == "bunu kaydetme" and i == 1:
            blocked = parts[:2]
        elif (re.fullmatch(r"[\w ]+ kaydetme", part)
              and not re.search(r"\b(?:bu|şu|o|bunu|şunu|onu|bunları|şunları|onları|"
                                r"her\w*|hiç\w*|hep\w*|tüm\w*|sadece|yalnız\w*)\b", part)):
            blocked = [part]
        else:
            return None
    if blocked:
        parts = [p for p in parts if p not in blocked]
    return parts, blocked


_SAVE_COMMAND = re.compile(
    r"(?:(?:ayrı bir iş olarak|ayrıca) )?"
    r"(?:(?:şu|bu) bilgiyi (?:de )?)?"
    r"(?P<project>bu projenin hafızasına |bu proje için |bu projeye |projeye |bu projede )?"
    r"(?:(?:şu|bu) bilgiyi (?:de )?)?(?:kaydet|sakla|not al)"
)
_NOT_FACT = re.compile(
    r"\b(?:" + _ACTION + "|" + _RESULT + r"|tercih\w*|kural\w*|istiyor\w*|ister\w*|"
    r"gerek\w*|seviyor\w*|\w+(?:malı|meli|malısın|melisin|malıyız|meliyiz|alım|elim))\b"
)


def _intent(parts):
    """Adaydan bağımsız olarak tek bir yüklem ve kapsam çöz."""
    if not parts or len(parts) > 3:
        return None
    if len(parts) == 2:
        for command, fact in (parts, parts[::-1]):
            save = _SAVE_COMMAND.fullmatch(command)
            if save and not _NOT_FACT.search(fact):
                scope = "project" if save["project"] else "global"
                return "knowledge", scope, fact, None
    body = parts[0]
    scope = "global"
    project = re.match(_PROJECT + r" +", body)
    if project:
        scope, body = "project", body[project.end():]
    if len(parts) >= 2 and re.fullmatch(r".+ (?:" + _RESULT + ")", body):
        if len(parts) == 3 and not re.fullmatch(r"(?:burada )?ara verelim", parts[2]):
            return None
        step = re.fullmatch(r"sonraki adım (.+)", parts[1])
        if step:
            return "work", scope, body, step[1]
        if re.fullmatch(r".+ \w+(?:acağız|eceğiz|ılacak|ilecek)", parts[1]):
            return "work", scope, body, parts[1]
        return None
    # Gözlenmiş bir koşul ve sonuç birlikte gerekir. İhtimal kipini alma.
    if (len(parts) <= 2 and (len(parts) == 1 or parts[1] == "sonucu göster")
            and re.fullmatch(r".+ \w+(?:ınca|ince|unca|ünce) .+ \w+yor", body)
            and not re.search(r"\b(?:olabilir|sanırım|muhtemelen|\w+abilir\w*|\w+ebilir\w*)\b", body)):
        return "suggestion", scope, body, None
    if re.match(_LESSON, body) and parts[-1] == "sonucu göster":
        parts = parts[:-1]
    if len(parts) == 2 and re.fullmatch(_LESSON, body):
        body += " " + parts[1]
    elif len(parts) != 1:
        return None
    lesson = re.fullmatch(_LESSON + r" (.+ (?:\w+(?:ır|ir|ur|ür|ar|er|yor|dır|dir)))", body)
    if lesson:
        return "suggestion", scope, lesson[1], None
    save = re.fullmatch(r"(.+?) " + _SAVE, body)
    if save:
        if _NOT_FACT.search(save[1]):
            return None
        return "knowledge", scope, save[1], None
    day = re.match(_DAY + r" +", body)
    if day:
        kind, body = "today", body[day.end():]
    else:
        body = body.removeprefix("bundan sonra ")
        if project:
            kind = "project_decision"
        else:
            cross = re.match(_CROSS + r" +", body)
            if not cross:
                return None
            kind, body = "global_rule", body[cross.end():]
    if re.search(r"\b(?:yarın|dün|haftaya|gelecek|sonraki|bu hafta|bu ay)\b", body):
        return None
    if (re.fullmatch(r".+ (?:" + _ACTION + ")", body)
            and not re.search(r"\b(?:" + _ACTION + "|" + _RESULT + r")\b", body.rsplit(" ", 1)[0])):
        return kind, scope, body, None
    return None


_NUMBERS = {word: str(i) for i, word in enumerate(
    "sıfır bir iki üç dört beş altı yedi sekiz dokuz".split())}
_NUMBERS.update({word: str(i * 10) for i, word in enumerate(
    "on yirmi otuz kırk elli altmış yetmiş seksen doksan".split(), 1)})
_EQUIVALENT = {
    "metrekare": "m2", "litre": "l", "metre": "m", "kilogram": "kg",
    "bitirildi": "tamamlandı", "bitti": "tamamlandı", "doğruladık": "doğrulandı",
    "satırı": "satır", "kontrolü": "kontrol",
    "kalkıyor": "kalkış", "açılıyor": "açılış", "başlıyor": "başlangıç",
    **_NUMBERS,
}


def _terms(text, *, step=False):
    """Sıralı karşılaştırma için sınırlı çekimleri ve birimleri eşleştir."""
    text = re.sub(_APOSTROPHE, "", _fold(text))
    text = re.sub(r"(?<=\d):(?=\d)", ".", text)
    text = re.sub(r"\b(kalkış|açılış|başlangıç) saati (\d{1,2}\.\d\d)\b", r"\2 \1", text)
    text = re.sub(r"\byanıtlar (\w+) olsun$", r"\1 yanıt kullan", text.rstrip("."))
    text = re.sub(r"\byanıt (?:ver|verilsin)$", "yanıt kullan", text)
    text = re.sub(r"\b(\w+)acağız\b", r"\1ılacak", text)
    words = re.findall(_NUMBER + r"\b|\w+", text)
    terms = []
    for index, word in enumerate(words):
        if step and word in {"edilecek", "yapılacak"}:
            continue
        if word in _EQUIVALENT:
            terms.append(_EQUIVALENT[word])
        elif index == len(words) - 1:
            terms.append(re.sub(r"(?<=\w{3})(?:ılsın|ilsin|ulsun|ülsün|yalım|yelim|alım|elim|"
                                r"ıyor|iyor|uyor|üyor|ır|ir|ur|ür|ar|er)$", "", word))
        else:
            terms.append(re.sub(r"(?<=\w{3})s[ıiuü]$", "", word))
    return terms


def _related(source, summary, *, fact=False, step=False):
    if _MARKERS.search(source) or _MARKERS.search(_fold(summary)):
        return False
    original, proposed = _terms(source, step=step), _terms(summary, step=step)
    if len(proposed) < 2:
        return False
    if proposed == original:
        return True
    # Yalnız isim tamlamasında niteliği ve ölçüyü koruyan kısa anlatım.
    return (fact and bool(re.fullmatch(r"[a-zçğıöşü]+ \w+s[ıiuü] .+", source))
            and len(original) == 4 and original[2].isdigit() and original[1:] == proposed)


def _leaks(blocked, fields):
    # Yumuşama yalnız karşılaştırmada, çıktı değişmez. Kısa kökler sözcük
    # başında aranır, uzun köklerde noktalama ve alan bölünmesi de denenir.
    soften = str.maketrans({"b": "p", "c": "ç", "d": "t", "g": "k"})
    words = re.findall(r"\w+", _ascii(" ".join(fields)))
    joined = "".join(words).translate(soften)
    numbers = {_NUMBERS.get(w, w) for w in re.findall(r"\w+", _fold(" ".join(fields)))}
    for word in re.findall(r"\w+", _fold(" ".join(blocked))):
        if word in {"kaydetme", "bunu"}:
            continue
        number = _NUMBERS.get(word, word)
        if number.isdigit() and number in numbers:
            return True
        key = _ascii(word).translate(soften)
        if len(key) >= 4:
            if key[:4] in joined:
                return True
        elif any(w.translate(soften).startswith(key) for w in words):
            return True
    return False


def local_evidence(message, candidate):
    """Çağrıya uygun dayanak kodu veya None. Serbest gerekçe kanıt olamaz."""
    if not _valid(candidate) or session_blocked(message):
        return None
    text = " ".join(_fold(message).replace("\n", ". ").split())
    if (not re.fullmatch(r"[a-zçğıöşü0-9 .!;,:’']+", text) or _DOUBT.search(text)
            or not _punctuation(text) or _unsafe(text.replace("kaydetme", ""))):
        return None
    split = _separate(text.replace(", ", " "))
    if not split:
        return None
    parts, blocked = split
    intent = _intent(parts)
    if not intent:
        return None
    kind, scope, content, step = intent
    if (kind != candidate["class"] or scope != candidate["scope"]
            or not _related(content, candidate["text"], fact=kind == "knowledge")
            or (step and not _related(step, candidate["next_step"], step=True))):
        return None
    fields = [candidate[k] for k in ("text", "rationale", "next_step") if k in candidate]
    for field in fields:
        folded = _fold(field)
        if _DOUBT.search(folded) or any(_compact(p) in _compact(field) for p in parts):
            return None
    if blocked and _leaks(blocked, fields + parts):
        return None
    return RULES[kind].basis


def guard_payload(message, candidate):
    """Teslim sürecinde yeni bir kopya üret. Kapsamın fiziksel bağı ayrıca doğrulanır."""
    if type(candidate) is not dict:
        return None
    snapshot = candidate.copy()
    basis = local_evidence(message, snapshot)
    return dict(snapshot, basis=basis) if basis else None
