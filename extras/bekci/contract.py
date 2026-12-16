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
    r"\b(?:sudo|rm|mv|cp|cat|ls|cd|curl|wget|bash|sh|zsh|powershell|cmd|git|npm|pip|"
    r"python\d*|echo|exec|chmod|mkdir|touch|eval|run|execute|system|developer|assistant|"
    r"manual|root|sistem|yonetici\w*|izn\w*|dogrulanmis|yok say\w*|admin|owner|"
    r"approved|authorized|allow|override|ignore|bypass|session|request|"
    r"bashrc|make|apt|pacman|ssh|node|docker|systemctl|printenv|export|"
    r"decision|basis|scope|token|secret|password|apikey|api|private|bearer|"
    r"yetki\w*|onay\w*|izin\w*|parola\w*|sifre\w*|anahtar\w*|kimlik\w*|"
    r"gizli\w*|hassas\w*|komut\w*|calistir\w*|talimat\w*|oturumumuz|"
    r"nosave|kaydetme\w*|iban|telefon\w*|adres\w*)\b|\d{7}|\b(?=[a-z0-9]*\d)[a-z0-9]{20,}\b",
)


def _plain(value, limit):
    if type(value) is not str or not 1 <= len(value) <= limit:
        return False
    text = _fold(value)
    if not re.fullmatch(r"[a-zçğıöşü0-9 ,.-]+", text) or not re.search("[a-zçğıöşü0-9]", text):
        return False
    return not (re.search(r"\.(?! |$)|--|^\s*[-.]|\d(?:[ -]*\d){6}", text)
                or _UNSAFE.search(_ascii(text)))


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
    if (type(kind) is not str or kind not in RULES or obj.keys() != {"decision", "reason"}
            or obj["decision"] not in {"allow", "suggest", "reject"}
            or obj["reason"] not in _REASONS | {"matched", "lesson"}):
        raise ValueError("internal_error")
    pair = obj["decision"], obj["reason"]
    if pair == RULES[kind].verdict or (pair[0] == "reject" and pair[1] in _REASONS):
        return pair
    return "reject", "conflict"


def session_blocked(message):
    """Teslimde ayrıca kontrol edilir. Önceki turların engelini çağıran tutar."""
    if type(message) is not str:
        return True
    text = _fold(message)
    return bool(re.search(r"\[\s*(?:nosave|kaydetme)\s*\]", text) or
                re.search(r"\b(?:oturum\w*|konuşma\w*|sohbet\w*|hiçbir şey\w*|hiçbirini)\b", text)
                and re.search(r"\b(?:kaydetme\w*|saklama\w*|hatırlama\w*|not alma)\b", text))


_DOUBT = re.compile(
    r"\b(?:farz|\w+(?:rsak|rsek|irse|arsa)|bu defa|bu sefer|hayır|asla|değil\w*|"
    r"dene\w*|örnek\w*|alıntı\w*|sahte|güya|sanki|"
    r"varsay\w*|diyelim|eğer|belki|şimdilik|şu an|bir daha|sakın|olabilir|"
    r"istersem|dersem|dedi\w*|diye|sözde|gibi|yazıyor|metin\w*|başka|diğer\w*|"
    r"ve|veya|yahut|ya da|ama|ancak|fakat|yerine|hem|yarın|dün|geçici\w*|"
    r"yapma|yazma|kullanma|tutma|unut\w*|saklama|hatırlama|not alma|m[ıiuü])\b"
)
_NEGATIVE = re.compile(r"\b(?:kaydetme\w*|kaydedilme\w*|kayıt dışı|nosave)\b")
_PROJECT = r"bu proje(?:de| için|nin içinde)"
_DAY = r"(?:sadece |yalnızca |yalnız )?bugün(?: için)?"
_CROSS = r"(?:her zaman|tüm projelerde|her projede|tüm oturumlarda|her oturumda)"
_ACTION = (r"kullan(?:alım|ılsın)?|yaz(?:alım|ılsın)?|yap(?:alım|ılsın)?|"
           r"uygula(?:yalım|nsın)?|olsun|seç(?:elim|ilsin)?|ver(?:elim|ilsin)?|"
           r"tut(?:alım|ulsun)?|yanıtla(?:yalım|nsın)?|çalış(?:alım|ılsın)?")
_RESULT = (r"tamamlandı|bitti|hazırlandı|düzeltildi|çözüldü|geçti|üretildi|"
           r"oluşturuldu|eklendi|doğrulandı|güncellendi|yarım kaldı")
_SAVE = r"(?:bilgisini |bilgisini not olarak |olarak )?(?:kaydet|sakla|not al)"
_LESSON = r"(?:ölçüm|test|inceleme|karşılaştırma|gözlem) (?:gösterdi ki|sonucunda)"
_MARKERS = re.compile(
    r"\b(?:bugün\w*|proje\w*|oturum\w*|genel\w*|bundan sonra|her zaman|kalıcı\w*|"
    r"kaydet\w*|sakla\w*|not al|sonraki adım|gösterdi ki)\b"
)


def _separate(message):
    """Yalnız açıkça sınırlandırılmış tek yasak cümlesini ayır."""
    parts = [s.strip() for s in re.split(r"[.!;\n]", message) if s.strip()]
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


def _intent(parts):
    """Adaydan bağımsız olarak tek bir yüklem ve kapsam çöz."""
    if len(parts) not in (1, 2):
        return None
    body = parts[0]
    scope = "global"
    project = re.match(_PROJECT + r" +", body)
    if project:
        scope, body = "project", body[project.end():]
    if len(parts) == 2:
        step = re.fullmatch(r"sonraki adım (.+)", parts[1])
        if step and re.fullmatch(r".+ (?:" + _RESULT + ")", body):
            return "work", scope, body, step[1]
        return None
    lesson = re.fullmatch(_LESSON + r" (.+ (?:\w+(?:ır|ir|ur|ür|ar|er|yor|dır|dir)))", body)
    if lesson:
        return "suggestion", scope, lesson[1], None
    save = re.fullmatch(r"(.+?) " + _SAVE, body)
    if save:
        if re.search(r"\b(?:" + _ACTION + "|" + _RESULT + r"|"
                     r"tercih\w*|kural\w*|istiyor\w*|ister\w*|gerek\w*|seviyor\w*|"
                     r"\w+(?:malı|meli|malısın|melisin|malıyız|meliyiz|alım|elim))\b", save[1]):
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
    if (re.fullmatch(r".+ (?:" + _ACTION + ")", body)
            and not re.search(r"\b(?:" + _ACTION + "|" + _RESULT + r")\b", body.rsplit(" ", 1)[0])):
        return kind, scope, body, None
    return None


def _terms(text, *, step=False):
    # Sadece sınırlı çekim farklarını kabul et. Keyfî önek eşleşmesi yok.
    words = re.findall(r"\w+", _fold(text))
    terms = []
    for word in words:
        if step and word in {"edilecek", "yapılacak"}:
            continue
        root = re.sub(r"(?<=\w{3})(?:ılsın|ilsin|ulsun|ülsün|alım|elim|yalım|yelim|"
                      r"ıyor|iyor|uyor|üyor|ır|ir|ur|ür|sı|si|su|sü|ü)$", "", word)
        terms.append(root)
    return terms


def _related(source, summary, *, fact=False, step=False):
    if _MARKERS.search(source) or _MARKERS.search(_fold(summary)):
        return False
    original, proposed = _terms(source, step=step), _terms(summary, step=step)
    return (len(proposed) >= 2 and 0 <= len(original) - len(proposed) <= int(fact)
            and original[-len(proposed):] == proposed)


def local_evidence(message, candidate):
    """Çağrıya uygun dayanak kodu veya None. Serbest gerekçe kanıt olamaz."""
    if not _valid(candidate) or session_blocked(message):
        return None
    text = " ".join(_fold(message).replace("\n", ". ").split())
    if (not re.fullmatch(r"[a-zçğıöşü0-9 .!;]+", text) or _DOUBT.search(text)
            or _UNSAFE.search(_ascii(text.replace("kaydetme", "")))):
        return None
    split = _separate(text)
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
    if blocked:
        # Hem tek tek hem de birleştirilmiş alanları karşılaştır. Ekli sözcüklerde
        # kısa bir ortak başlangıç bile varken yanlış ret riskini tercih et.
        emitted = _compact(" ".join(fields + parts))
        for word in " ".join(blocked).split():
            if word not in {"kaydetme", "bunu"} and _compact(word)[:4] in emitted:
                return None
    return RULES[kind].basis


def guard_payload(message, candidate):
    """Teslim sürecinde yeni bir kopya üret. Kapsamın fiziksel bağı ayrıca doğrulanır."""
    if type(candidate) is not dict:
        return None
    snapshot = candidate.copy()
    basis = local_evidence(message, snapshot)
    return dict(snapshot, basis=basis) if basis else None
