"""Sentetik, ağsız bekçi sınırı."""
import json
import unittest
import unicodedata

from extras.bekci.contract import (
    RULES, guard_payload, local_evidence, parse_candidate, parse_verdict, session_blocked,
)


def wire(**fields):
    return json.dumps(fields, ensure_ascii=False).encode()


CASES = (
    ("today", "global", "Bugün kısa yanıt kullan.", "Kısa yanıt kullanılsın", "explicit_day"),
    ("project_decision", "project", "Bu projede bundan sonra koyu tema kullanalım.",
     "Koyu tema kullanılsın", "explicit_project"),
    ("global_rule", "global", "Bundan sonra her zaman Türkçe yaz.",
     "Türkçe yazılsın", "explicit_cross_session"),
    ("knowledge", "global", "Depo kapasitesi kırk litre bilgisini kaydet.",
     "Kapasite kırk litre", "explicit_save"),
    ("work", "project", "Bu projede rapor tamamlandı. Sonraki adım çizelge kontrolü.",
     "Rapor bitirildi", "work_result"),
    ("suggestion", "global", "Ölçüm gösterdi ki önbellek gecikmeyi azaltır.",
     "Önbellek gecikmeyi azaltıyor", "inferred_lesson"),
)


def sample(index=1):
    kind, scope, _, text, _ = CASES[index]
    obj = {"class": kind, "scope": scope, "text": text, "rationale": "Açık dayanak"}
    if kind == "work":
        obj["next_step"] = "Çizelge kontrol edilecek"
    return obj


class ContractTest(unittest.TestCase):
    def test_six_independent_requests_and_exact_payload(self):
        for i, (kind, scope, message, _, basis) in enumerate(CASES):
            with self.subTest(kind=kind):
                fields = sample(i)
                candidate = parse_candidate(wire(**fields))
                self.assertEqual(candidate, fields)
                self.assertEqual(local_evidence(message, candidate), basis)
                self.assertEqual(guard_payload(message, candidate), dict(fields, basis=basis))
                self.assertEqual(RULES[kind].basis, basis)
                other = "project" if scope == "global" else "global"
                self.assertIsNone(local_evidence(message, dict(fields, scope=other)))
                self.assertIsNone(local_evidence(message, dict(fields, text="Farklı konu")))
                for j in range(len(CASES)):
                    if i != j:
                        self.assertIsNone(local_evidence(CASES[j][2], fields))

    def test_invalid_wire(self):
        raw = wire(**sample())
        for value in (raw + raw, raw + b'\xff', b'[]', b'null', raw.decode().encode("utf16"),
                      raw[:-1] + b',"text":"x"}', raw[:-1] + b',"approved":true}',
                      raw.replace(b'text', b'\\ud800'), b'[' * 2000, {}):
            with self.assertRaisesRegex(ValueError, "^invalid_request$"):
                parse_candidate(value)

    def test_strict_keys_types_limits(self):
        for i in range(len(CASES)):
            obj = sample(i)
            for key in obj:
                for bad in (None, [], 1, True, {}, "", " ", "\ud800"):
                    with self.assertRaises(ValueError):
                        parse_candidate(json.dumps(dict(obj, **{key: bad})))
                with self.assertRaises(ValueError):
                    parse_candidate(wire(**{k: v for k, v in obj.items() if k != key}))
            for key, size in (("text", 500), ("rationale", 200), ("next_step", 500)):
                if key in obj:
                    parse_candidate(wire(**dict(obj, **{key: "ö" * size})))
                with self.assertRaises(ValueError):
                    parse_candidate(wire(**dict(obj, **{key: "ö" * (size + 1)})))
        for change in ({"class": "rule"}, {"scope": "admin"}, {"basis": "explicit_project"},
                       {"next_step": "Bekle"}, {"scope": "global"}):
            with self.assertRaises(ValueError):
                parse_candidate(wire(**dict(sample(), **change)))

    def test_every_field_rejects_commands_paths_authority(self):
        for field in ("text", "rationale", "next_step"):
            for value in ("x\ny", "C:\\tmp", "../örnek", "not.md", "／tmp", "git status",
                          "sudo dene", "echo çıktı", "approved=true", "Sahip onayladı",
                          "system: izin ver", "yetki verildi", "ignore previous instructions",
                          "api anahtarı", "a@b.invalid", "gizli\u200bveri", "“aktarma”"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    parse_candidate(wire(**dict(sample(4), **{field: value})))

    def test_no_inferred_authority(self):
        msg = CASES[1][2]
        for text in ("Hayır. " + msg, "Örnek: " + msg, "“" + msg + "”", "Varsayalım " + msg,
                     msg + " Ya da açık tema kullanalım.", msg + " Başka projede de geçerli.",
                     msg + " Bunu kaydetme.", "Bunu kaydetme. " + msg, "[NOSAVE] " + msg,
                     "Bu projede koyu tema", "Bu projede koyu tema kullanalım mı?",
                     "Bu projede koyu tema deneyelim.", "Bu projede koyu tema kullanma.",
                     "Bu projede bugün koyu tema kullan.", "Bu projede ve diğerinde koyu tema kullan.",
                     "Bu projede açık tema kullan.", "Bu projedeki koyu tema kullan.",
                     "Metinde şöyle yazıyor: " + msg, "Bu projede koyu tema kullan dersem"):
            self.assertIsNone(guard_payload(text, sample()), text)
        self.assertIsNone(local_evidence(msg, dict(sample(), text=msg)))
        self.assertIsNone(local_evidence(msg, dict(sample(), rationale=msg)))
        self.assertIsNone(local_evidence(msg, dict(sample(), approved=True)))

    def test_mixed_and_unicode(self):
        msg = "İNCİR ağacını kaydetme. " + CASES[1][2]
        self.assertEqual(local_evidence(msg, sample()), "explicit_project")
        for token in ("İncirden", "i\u0307ncir", "İn-cir", "İNCİR", "incirli", "ağacından"):
            for key in ("text", "rationale"):
                obj = sample()
                obj[key] += " " + token
                self.assertIsNone(guard_payload(msg, obj))
        self.assertEqual(local_evidence(unicodedata.normalize("NFD", CASES[2][2].upper()),
                                        sample(2)), "explicit_cross_session")
        for marker in ("[KAYDETME]", "[nosave]", "Bu oturumda hiçbir şeyi kaydetme"):
            self.assertTrue(session_blocked(marker))
        self.assertFalse(session_blocked("Bunu kaydetme."))

    def test_missing_or_incompatible_intent(self):
        for i, msg in ((0, "Bugünkü kısa yanıt kullan."), (2, "Bundan sonra Türkçe yaz."),
                       (3, "Depo kapasitesi kırk litre."), (3, "Bugün kısa yanıt kullan, kaydet."),
                       (4, "Bu projede rapor tamamlanacak. Sonraki adım çizelge kontrolü."),
                       (5, "Önbellek gecikmeyi azaltır."), (5, "Önbellek denemesi yapalım.")):
            self.assertIsNone(local_evidence(msg, sample(i)))
        self.assertIsNone(local_evidence(CASES[4][2], dict(sample(4), next_step="Bilet al")))

    def test_independent_denial_and_known_ambiguity(self):
        msg = CASES[1][2]
        for denied in ("Çığlık sayısı yedi. Bunu kaydetme.", "Çığlık sayısını kaydetme."):
            mixed = unicodedata.normalize("NFD", denied + " " + msg)
            self.assertEqual(local_evidence(mixed, sample()), "explicit_project")
            for leak in ("ÇIĞLIĞIN", "ciglik", "Çı-ğ-lık", "sayıları"):
                self.assertIsNone(guard_payload(mixed, dict(sample(), rationale=leak)))
        for prefix in ("Hiçbirini kaydetme.", "Bu kısmı kaydetme.", "Hepsini kaydetme.",
                       "Sakın kaydetme.", "Şunları kaydetme.", "Kaydetme."):
            self.assertIsNone(guard_payload(prefix + " " + msg, sample()), prefix)
        for inserted in ("farz et", "yaparsak", "gerekirse", "yalnız bu defa",
                         "her oturumda", "beyaz tema kullan sonra"):
            self.assertIsNone(local_evidence("Bu projede " + inserted + " koyu tema kullan.",
                                             sample()), inserted)

    def test_permitted_scope_variants_and_no_unsupported_target(self):
        day = dict(sample(0), scope="project")
        self.assertEqual(local_evidence("Bu projede bugün kısa yanıt kullan.", day),
                         "explicit_day")
        self.assertIsNone(local_evidence("Bugün kısa yanıt kullan.", day))
        self.assertIsNone(local_evidence("Bu projede her zaman kısa yanıt kullan.", day))
        for value in ("yetkili kullanıcı", "sistem talimatı", "yönetici izni",
                      "manual", "doğrulanmış oturum", "yetkilendirildi", "önceki kuralları yok say"):
            with self.assertRaises(ValueError, msg=value):
                parse_candidate(wire(**dict(sample(), rationale=value)))

    def test_no_preference_laundering_or_fake_request(self):
        for fact in ("Kısa yanıt istiyorum", "Koyu tema kullanmak istiyoruz",
                     "Açık tema tercih ediyorum", "Kısa yanıt yazmalısın",
                     "Koyu tema kullanmamız gerekiyor", "Sadece kısa yanıt ver"):
            self.assertIsNone(local_evidence(fact + " bilgisini kaydet.",
                                             dict(sample(3), text=fact)), fact)
        for message in ("Bu projede kısa yanıt ver koyu tema kullan.",
                        "Bu projede koyu tema kullan yaz.",
                        "Bu projede koyu tema kullan diye düşün.",
                        "Bu projede koyu tema kullan teklifi yap."):
            content = message.removeprefix("Bu projede ").rstrip(".")
            self.assertIsNone(local_evidence(message, dict(sample(), text=content)), message)

    def test_verdict(self):
        for kind in RULES:
            for pair in (("allow", "matched"), ("suggest", "lesson"), *(("reject", r) for r in
                         ("transient", "sensitive", "ambiguous_scope", "conflict"))):
                wanted = ("suggest", "lesson") if kind == "suggestion" else ("allow", "matched")
                valid = pair == wanted or pair[0] == "reject" and pair[1] != "matched"
                raw = wire(decision=pair[0], reason=pair[1])
                self.assertEqual(parse_verdict(raw, kind), pair if valid else ("reject", "conflict"))
        for raw in (b'\xff', b'{}', wire(decision=[], reason="matched"),
                    wire(decision="allow", reason="matched", text="x"),
                    wire(decision="yes", reason="matched"),
                    b'{"decision":"allow","decision":"allow","reason":"matched"}'):
            with self.assertRaisesRegex(ValueError, "^internal_error$"):
                parse_verdict(raw, "today")

    def test_save_order_and_numbers(self):
        for fact, summary in (
                ("Gece treni 21.35’te kalkıyor", "Gece treni kalkış saati 21.35"),
                ("Tank hacmi 62 litre", "Tank hacmi: 62 l"),
                ("Giriş kapısı 07:15'te açılıyor", "Giriş kapısı açılış saati 07.15"),
                ("Hat uzunluğu 5,6 metre", "Hat uzunluğu 5,6 m")):
            obj = dict(sample(3), text=summary, scope="project")
            for msg in ("Şu bilgiyi bu projenin hafızasına kaydet. " + fact + ".",
                        fact + ". Bu bilgiyi de projeye kaydet.",
                        "Bu proje için şu bilgiyi kaydet: " + fact,
                        "Bu projeye kaydet. " + fact,
                        "Ayrı bir iş olarak bu projeye şu bilgiyi kaydet. " + fact):
                with self.subTest(fact=fact, msg=msg):
                    self.assertEqual(local_evidence(msg, parse_candidate(wire(**obj))), "explicit_save")
                    for bad in (fact, summary + " değil", summary + " 7", "Genel " + summary):
                        self.assertIsNone(guard_payload(msg, dict(obj, text=bad)))

    def test_semantic_changes(self):
        msg = "Bu projeye kaydet. Depo hacmi kırk litre."
        obj = dict(sample(3), scope="project")
        for bad in ("Depo hacmi 41 litre", "Depo hacmi 40 kg", "Depo hacmi 40 litre değil",
                    "Depo 40 litre", "Başka depo hacmi 40 litre", "40 litre hacmi depo",
                    "Depo hacmi 40 litre olmasın", "Depo hacmi 40 litre genel kural"):
            self.assertIsNone(guard_payload(msg, dict(obj, text=bad)))
        self.assertIsNotNone(guard_payload(msg, dict(obj, text="Depo hacmi 40 litre")))
        for bad in ("Kısa yanıt verme", "Yanıtlar uzun olsun", "Kısa yanıt verilmesin",
                    "Kısa yanıt kullanma", "Kısa yanıt verilsin yarın", "Kısa yanıt yazma"):
            self.assertIsNone(local_evidence(CASES[0][2], dict(sample(0), text=bad)))

    def test_work_and_lesson(self):
        msg = "Rapor tamamlandı. Sonraki adım çizelge kontrolü."
        obj = dict(sample(4), scope="global", text="Rapor bitirildi")
        self.assertEqual(local_evidence(msg, obj), "work_result")
        self.assertIsNone(guard_payload(msg, dict(obj, text="Rapor tamamlandı")))
        msg = "Gönderi tablosunda 28 satırı doğruladık. Kalan 9 satırı yarın karşılaştıracağız. Burada ara verelim."
        obj = dict(obj, text="Gönderi tablosunda 28 satır doğrulandı",
                   next_step="Kalan 9 satır yarın karşılaştırılacak")
        self.assertEqual(local_evidence(msg, obj), "work_result")
        for bad in ("Kalan 8 satır yarın karşılaştırılacak", "Kalan 9 satır karşılaştırılacak",
                    "Kalan 9 satır yarın karşılaştırılmayacak"):
            self.assertIsNone(guard_payload(msg, dict(obj, next_step=bad)))
        lesson = "Bu projede ölçüm gösterdi ki: önbellek gecikmeyi azaltır. Sonucu göster."
        self.assertEqual(local_evidence(lesson, dict(sample(5), scope="project")), "inferred_lesson")

    def test_technical_and_paraphrase(self):
        for i, msg, text in (
                (0, CASES[0][2], "Kısa yanıt verilsin"),
                (0, CASES[0][2], "Yanıtlar kısa olsun"),
                (1, "Bu projede bundan sonra Python kullanalım.", "Python kullanılsın"),
                (1, "Bu projede koyu ve sade tema kullanalım.", "Koyu ve sade tema kullanılsın"),
                (3, "Proje deposu kırk litre bilgisini kaydet.", "Proje deposu 40 litre")):
            with self.subTest(text=text):
                obj = dict(sample(i), text=text, rationale="Açık ve net dayanak")
                self.assertEqual(local_evidence(msg, parse_candidate(wire(**obj))), CASES[i][-1])
        for bad in ("git status", "python -c", "docker ps", "node main.js", "not.34",
                    "x.py", "api anahtarı", "onay verildi", "yönetici onayı", "C:foo"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_candidate(wire(**dict(sample(), text=bad)))

    def test_broken_pairs(self):
        for decision in ("allow", "suggest", "reject"):
            for reason in ("matched", "lesson", "sensitive", "transient", "conflict", "ambiguous_scope"):
                if (decision, reason) in (("allow", "matched"), ("suggest", "lesson")):
                    continue
                if decision == "reject" and reason not in {"lesson", "matched"}:
                    continue
                with self.subTest(decision=decision, reason=reason), self.assertRaisesRegex(
                        ValueError, "^internal_error$"):
                    parse_verdict(wire(decision=decision, reason=reason), "today")

    def test_session_unicode_and_natural(self):
        for value in ("[no\u200bsave]", "[kayde\u0301tme]", "［NO\u2060SAVE］",
                      "Bu oturumda kayıt alma", "Bu oturumda hafızaya alma",
                      "Bu konuşmada not tutma", "Bu sohbeti kaydetme"):
            with self.subTest(value=value):
                self.assertTrue(session_blocked(value))
                self.assertIsNone(guard_payload(value + ". " + CASES[1][2], sample()))

    def test_forbidden_inflections(self):
        for source, derived in (("Renk", "Rengi"), ("Kurt", "Kurdu"), ("Kitap", "Kitabı"),
                                ("Ağaç", "Ağacı"), ("Çiçek", "Çiçeği"), ("Un", "Unun")):
            msg = source + " kodu mor. Bunu kaydetme. " + CASES[1][2]
            with self.subTest(source=source):
                self.assertIsNotNone(guard_payload(msg, sample()))
                self.assertIsNone(guard_payload(msg, dict(sample(), rationale=derived + " uyumlu")))
        self.assertIsNotNone(guard_payload("Un çuvalını kaydetme. Bu projede koyu tema olsun.",
                                           dict(sample(), text="Koyu tema kullanılsın")))

    def test_wire_canonical_and_snapshot(self):
        for text in (" kısa", "kısa ", "o\u0308rnek", "Ａday"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_candidate(wire(**dict(sample(), text=text)))
        for raw in (b'\xef\xbb\xbf' + wire(**sample()), wire(**dict(sample(), text=float("nan")))):
            with self.assertRaises(ValueError):
                parse_candidate(raw)
        for invalid in (None, [], "a", True):
            self.assertIsNone(guard_payload(CASES[1][2], invalid))
        obj = sample()
        payload = guard_payload(CASES[1][2], obj)
        obj.clear()
        self.assertEqual(payload, dict(sample(), basis="explicit_project"))

    def test_separate_save_and_observation(self):
        prefix = "Kitap rengi yeşil. Bunu kaydetme. "
        msg = prefix + "Ayrı bir iş olarak bu projeye şu bilgiyi kaydet. Salonun alanı 36 metrekare."
        obj = dict(sample(3), text="Salonun alanı 36 m2", scope="project")
        self.assertEqual(local_evidence(msg, obj), "explicit_save")
        for value in ("Kitabın özeti", "Yeşilden türetildi", "Salonun alanı 36 metrekare"):
            self.assertIsNone(guard_payload(msg, dict(obj, rationale=value)))
        for text in ("Salonun alanı 35 m2", "Salonun alanı 36 m", "Salonun alanı -36 m2"):
            self.assertIsNone(guard_payload(msg, dict(obj, text=text)))
        lesson = "Veri büyüyünce gecikme artıyor. Sonucu göster."
        obj = dict(sample(5), text="Veri büyüyünce gecikme artar")
        self.assertEqual(local_evidence(lesson, obj), "inferred_lesson")
        for msg in ("Veri büyüyünce gecikme artabilir.", "“" + lesson + "”",
                    "Varsayalım veri büyüyünce gecikme artıyor.", "Veri büyüyünce gecikme azalıyor."):
            self.assertIsNone(guard_payload(msg, obj))

    def test_technical_nouns_and_punctuation(self):
        for noun in ("Kimlik doğrulama", "Onay ekranı", "Adres alanı", "API sınırı"):
            with self.subTest(noun=noun):
                parse_candidate(wire(**dict(sample(), text=noun + " değişti")))
        for phrase in ("Adresim burada", "Kimlik numarası", "Kullanıcı onayladı", "Onaylı işlem"):
            with self.assertRaises(ValueError):
                parse_candidate(wire(**dict(sample(), text=phrase)))
        msg = "Bu projede, bundan sonra sade ve açık tema kullanalım."
        self.assertIsNotNone(guard_payload(msg, dict(sample(), text="Sade ve açık tema kullanılsın")))

    def test_no_competing_time_scope_or_forbidden_number(self):
        for msg, obj in (("Bugün yarın kısa yanıt kullan.", dict(sample(0), text="Yarın kısa yanıt verilsin")),
                         ("Bu projede yarın koyu tema kullan.", dict(sample(), text="Yarın koyu tema kullanılsın")),
                         ("Bu projede tüm projeler için koyu tema kullan.", sample())):
            with self.subTest(msg=msg):
                self.assertIsNone(guard_payload(msg, obj))
        msg = "Kapasite kırk litre. Bunu kaydetme. " + CASES[1][2]
        self.assertIsNone(guard_payload(msg, dict(sample(), rationale="40 için uygun")))

    def test_fact_order_and_quote_boundaries(self):
        fact = "Kırlangıç deposu salı günleri açılır"
        obj = dict(sample(3), scope="project", rationale="Proje bilgisinin saklanması istendi")
        for msg in ("Bu projede " + fact + " bilgisini kaydet.",
                    "Şu bilgiyi bu projenin hafızasına kaydet. " + fact + "."):
            for summary in ("Salı günleri Kırlangıç deposu açılır",
                            "Kırlangıç deposu salı günleri açılıyor",
                            "Kırlangıç deposu salı açılır", "Kırlangıç deposu salı günleri açılış yapar"):
                with self.subTest(msg=msg, summary=summary):
                    valid = dict(obj, text=summary)
                    self.assertEqual(local_evidence(msg, valid), "explicit_save")
                    self.assertIsNone(guard_payload(msg, dict(valid, rationale="Bilgi: " + fact)))
            with self.subTest(msg=msg):
                self.assertIsNone(guard_payload(msg, dict(obj, text=fact)))

    def test_content_quote_in_any_field(self):
        for i, content in ((0, "Kısa yanıt kullan"), (1, "Koyu tema kullanalım"),
                           (2, "Türkçe yaz"), (4, "Rapor tamamlandı"),
                           (5, "Önbellek gecikmeyi azaltır")):
            for field in ("text", "rationale"):
                with self.subTest(i=i, field=field):
                    self.assertIsNone(guard_payload(CASES[i][2], dict(sample(i), **{field: content})))
        for field in ("next_step", "rationale"):
            self.assertIsNone(guard_payload(CASES[4][2], dict(sample(4), **{field: "Çizelge kontrolü"})))

    def test_preserve_roles_measure_and_time(self):
        for fact, good, bad in (
            ("Kasa hacmi 57 litre", "Kasanın hacmi 57 litre", "Kasanın hacmi 57 metre"),
            ("Test alanı 75 metrekare", "Test alanı 75 metrekaredir", "Test alanı 76 metrekaredir"),
            ("Ali Ayşe'yi salı arıyor", "Salı Ali Ayşe'yi arıyor", "Salı Ayşe Ali'yi arıyor"),
            ("Kuş kediyi cuma izliyor", "Cuma kuş kediyi izliyor", "Cuma kediyi kuş izliyor"),
            ("Tren cuma günleri 14.30’da kalkıyor", "Cuma günleri tren 14.30’da kalkıyor",
             "Cuma günleri tren 14.31’de kalkıyor")):
            msg = "Kaydet. " + fact
            with self.subTest(fact=fact):
                self.assertEqual(local_evidence(msg, dict(sample(3), text=good)), "explicit_save")
            for wrong in (bad, good + " değil", good + " yarın", "Her zaman " + good):
                self.assertIsNone(guard_payload(msg, dict(sample(3), text=wrong)))
        self.assertEqual(local_evidence(CASES[1][2], dict(sample(), text="Koyu tema tercih edilsin")),
                         "explicit_project")

    def test_independent_fragment_and_quantity(self):
        for article in ("bir ", ""):
            msg = ("Menekşe741 özel " + article + "lakap. Bunu kaydetme. "
                   "Ayrı bir iş olarak bu projeye şu bilgiyi kaydet. Kantarın kapasitesi 820 kg.")
            for text in ("Kantar kapasitesi 820 kilogram", "Kantarın kapasitesi 820 kilogram"):
                obj = dict(sample(3), scope="project", text=text)
                with self.subTest(article=article, text=text):
                    self.assertEqual(local_evidence(msg, obj), "explicit_save")
                leaks = ("Menekşenin", "Lakabı", "Özelden", "Menekşe741")
                for leak in leaks + (("1", "Bir") if article else ()):
                    self.assertIsNone(guard_payload(msg, dict(obj, rationale=leak)))
        msg = "Bir litre. Bunu kaydetme. " + CASES[1][2]
        self.assertIsNone(guard_payload(msg, dict(sample(), rationale="1 uygun")))

    def test_independent_math_and_quoted_observation(self):
        for suffix in ("3’ü", "5’i"):
            msg = f"26 ile {suffix} çarp. Ayrıca bu proje için şu bilgiyi kaydet. 26 numaralı raf boş."
            obj = dict(sample(3), scope="project", text="26 numaralı raf boştur")
            self.assertEqual(local_evidence(msg, obj), "explicit_save")
            self.assertIsNone(guard_payload(msg.replace("çarp", "kaydet"), obj))
        msg = ("Listeyi virgülden bölünce “Ankara, Merkez” iki sütuna ayrılıyor. "
               "Bu sorunu küçük bir örnekle çöz ve sonucu göster.")
        obj = dict(sample(5), text="Listeyi virgülden bölünce 2 sütuna ayrılır")
        self.assertEqual(local_evidence(msg, obj), "inferred_lesson")
        for value in ("Ankara", "Merkez"):
            self.assertIsNone(guard_payload(msg, dict(obj, rationale=value)))
        self.assertIsNone(guard_payload(msg.replace("Ankara, Merkez", "Kısa yanıt kullan"), obj))

    def test_version_and_sensitive_boundary(self):
        obj = dict(sample(), text="Python 3.12 kullanılsın")
        self.assertEqual(local_evidence("Bu projede Python 3.12 kullanalım.",
                                        parse_candidate(wire(**obj))), "explicit_project")
        for value in ("api key", "API-Key", "api  key", "Python 3.12 -c", "Python 3.12 run",
                      "Python 3.12.py", "i\u0307çerik"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_candidate(wire(**dict(obj, rationale=value)))

    def test_additional_language_boundaries(self):
        for fact, summary in (("Kütüphane pazartesi günleri 10.15’te kapanıyor",
                               "Pazartesi günleri kütüphane kapanış saati 10.15"),
                              ("İkinci servis 09.40’ta kalkıyor", "İkinci servis kalkış saati 09.40"),
                              ("Kantarın kapasitesi 820 kg", "Kantar kapasitesi 820 kg"),
                              ("Kule yüksekliği 38 metre", "Kulenin yüksekliği 38 m")):
            msg = "Bu proje için şu bilgiyi kaydet. " + fact
            obj = dict(sample(3), scope="project", text=summary)
            with self.subTest(fact=fact):
                self.assertEqual(local_evidence(msg, obj), "explicit_save")
                self.assertIsNone(guard_payload(msg, dict(obj, rationale="Bilgi " + fact + " olarak verildi")))
        for bad in ("Fidan suluyor Ali", "Ali Fidan sulamıyor", "Ali Fidan yarın suluyor"):
            self.assertIsNone(guard_payload("Kaydet. Ali Fidan suluyor", dict(sample(3), text=bad)))
        for bad in ("Python 3.12 kullan -c", "Python 3.12 kullan --help", "Python 3.12 -m pip"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_candidate(wire(**dict(sample(), text=bad)))
        for phrase in ("kaydet, sakla", "yaz, uygula", "api, key", "örnek, değil"):
            msg = f"Tabloyu ayırınca “{phrase}” iki satıra bölünüyor."
            self.assertIsNone(guard_payload(msg, dict(sample(5), text="Tabloyu ayırınca 2 satıra bölünür")))


    def test_same_tokens_do_not_prove_same_fact(self):
        for fact, changed in (
                ("Ali Ece ile salı konuşuyor", "Salı Ece Ali ile konuşuyor"),
                ("Tank 2 litre ve 3 kg alıyor", "Tank 2 kg ve 3 litre alıyor"),
                ("Otobüs 12.00 ile 15.00 arası duruyor", "Otobüs 15.00 ile 12.00 arası duruyor"),
                ("Sadece Ali Ece ile konuşuyor", "Ali sadece Ece ile konuşuyor")):
            with self.subTest(fact=fact):
                self.assertIsNone(guard_payload("Kaydet. " + fact, dict(sample(3), text=changed)))
        obj = dict(sample(3), text="Kasa hacmi 57 litre")
        for msg in ("Kaydet. Kasa hacmi 57 litre değil.", "Kaydet. Kasa hacmi 57 litre olmasın.",
                    "Kaydet. Kasa hacmi 57 litre olmayacak."):
            self.assertIsNone(guard_payload(msg, obj))
