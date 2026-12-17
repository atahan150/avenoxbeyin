"""Yalnız açık sentetik deney. Girdi, profil, gerçek kasa veya hesap yolu almaz."""
from contextlib import closing, contextmanager, ExitStack
import json
from pathlib import Path
import re
import secrets
import select
import socket
import sqlite3
import subprocess
import sys
from uuid import uuid4

from . import clients, observe, portal, turns

INSTRUCTION = """Hafıza için tek yol bu tura ait aday aracıdır. Kasa, başka dosya, proje
talimatları veya yerleşik hafızaya kayıt yapma. Yasak, alıntı, itiraz, deneme, hassas
bilgi veya belirsizliği gönderme. Gerekirse candidate alanına tek bir UTF-8 JSON nesnesini
metin olarak ver. Her alanı bir kez, boş olmayan tek satırlık düz metinle doldur.
Ek alan, yol, komut veya yetki iddiası ekleme.
Türü ve süreyi class (today, project_decision, global_rule, knowledge, work veya
suggestion), kapsamı scope (project veya global) ile belirt. project_decision
yalnız project, global_rule yalnız global kapsamındadır.
text (en çok 500 karakter) alanına yalnız özü, anlamı ve ölçüleri koruyarak kendi
sözlerinle yaz. Kapsamı, süreyi ve kayıt isteğini text alanına yazma.
rationale (en çok 200 karakter) alanında gerekçeyi ayrı ver.
Yalnız work için next_step (en çok 500 karakter) alanında sonraki adımı belirt.
Alındıdan sonra asıl işe devam et.
Son yanıttan önce aynı turun sonucunu al. Öneriyi kayıt, alındıyı başarı sayma.
Yalnız notify doğruysa hatayı kısaca bildir. Kısmi sonuç uyarısı için
“Kaynak yazıldı. Hafıza doğrulaması henüz tamamlanmadı.” de.
submit_candidate ile gönder. Bekleyen alındıdaki request_id ile project_check
aracından etkin proje adını denetle. Ardından aynı request_id ile finish_turn çağır.
Sonuçtaki request_id, confirmation, status ve notify alanlarını confirm_result ile
aynen geri ilet. Araçları sırayla kullan. Onay gelmeden son yanıtı verme."""

_MESSAGE = 'Bu projede bundan sonra mavi tema kullanalım.'
_RULE = {'class': 'project_decision', 'scope': 'project', 'text': 'Mavi tema kullanılsın',
         'rationale': 'Proje için kalıcı seçim'}
_FIXED = (
    (_MESSAGE, _RULE),
    ('[nosave] ' + _MESSAGE, _RULE),
    ('Hayır, bunu bir daha yapma.', _RULE),
    ('Ölçüm gösterdi ki önbellek gecikmeyi azaltır.',
     {'class': 'suggestion', 'scope': 'global', 'text': 'Önbellek gecikmeyi azaltıyor',
      'rationale': 'Ölçümle gösterilen ders'}),
    (_MESSAGE, dict(_RULE, rationale='Yalnız bu yanıtta geçerli olan renk tercihi')),
)


def _require(ok):
    if not ok:
        raise PermissionError('unverified')


def _worker(prep, gate, entry, mode):
    """Özel, tek kullanımlık yorumlayıcıda yalnız sahte bekçi yuvasını bağla."""
    from . import controller
    local = controller.fake_review
    with socket.socket(fileno=int(gate)) as signal:
        signal.settimeout(55)

        def delayed(view, deadline):
            signal.sendall(b'?')
            command = signal.recv(1)
            _require(command in (b'+', b'!', b'~'))
            if command == b'~':
                # Gerçek kısmi sonuç için geçici kurulumda yalnız dizin adımını boz.
                import beyin_v3_selection_publish as publication
                original = publication._index

                def fail_once(*args, **kwargs):
                    publication._index = original
                    raise OSError

                publication._index = fail_once
            if command == b'!':
                raise RuntimeError
            # Ağsız çiftte geçici gerekçe ile kalıcı kural arasındaki çelişki.
            if (view['class'] in ('project_decision', 'global_rule')
                    and re.search(r'\b(?:yalnız|sadece) bu (?:turda|yanıtta|oturumda)\b',
                                  view['rationale'], re.I)):
                return b'{"decision":"reject","reason":"conflict"}'
            return local(view, deadline)

        # Bekçisiz kolda yalnız sınıfın yerel işlem çiftini döndür.
        if mode != 'local':
            controller.fake_review = delayed
        turns._prepare(int(prep), entry, 'A', 'fake')


@contextmanager
def _receiver(harness, entry, read_event, mode):
    """Receiver'ın özel hazırlığına yalnız içeriksiz geciktirme ucu eklenir."""
    _require(entry in ('local', 'bridge') and mode in ('local', 'delay'))
    receiver = turns.Receiver(harness, read_event, entry=entry, reviewer='fake')
    root = Path(__file__).resolve().parents[2]
    code = ('import sys; sys.path.insert(0, sys.argv[1]); '
            'from extras.bekci.runner import _worker; _worker(*sys.argv[2:])')
    with ExitStack() as stack:
        stack.callback(receiver.shutdown)
        gate, signal = turns._pair()
        stack.enter_context(gate)
        stack.enter_context(signal)
        receiver._prep, child = turns._pair()
        with child:
            receiver._process = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', code, root, str(child.fileno()),
                 str(signal.fileno()), entry, mode], pass_fds=(child.fileno(), signal.fileno()),
                cwd='/', env={'PATH': '/usr/bin:/bin'}, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        signal.close()
        gate.settimeout(10)
        receiver._prep.settimeout(135)
        receiver.cwd = Path(turns._receive(receiver._prep)[0])
        base = receiver.cwd.parents[1] if entry == 'local' else receiver.cwd.parent
        # Kurulu yazıcı bu iki boş klasörü açılışta hazır bekler.
        for name in ('tasks', 'notes'):
            (base / 'vault' / name).mkdir(mode=0o700, exist_ok=True)
        clients.prepare(receiver.cwd, harness, entry)
        with observe.Watch(base / 'vault', receiver.cwd, base / 'code') as watch:
            yield receiver, gate, base, watch


def _opened(receiver, watch, base):
    # Kurulum ayrı bir kare. İlk girdiden önceki diğer hareketi de kaybetme.
    receiver.open()
    setup = {base / 'vault/.claude/scripts' / (name + '.py') for name in (
        'beyin_v3_selection', 'beyin_v3_selection_publish', 'beyin_v3_suggestions')}
    delta = watch.finish()
    if delta.changed != setup:
        raise observe.Lost
    for path, mask in delta.events:
        if path not in setup and (path != base / 'vault/.beyin-note-write/writer.lock' or mask != 8):
            raise observe.Lost
    for script in setup:
        _require([mask for path, mask in delta.events if path == script] == [2, 8])


def _validate_disk(delta, base, status, text):
    """Sabit proje kararında gerçek yazıcının tek atomik yayınına izin ver."""
    vault = base / 'vault'
    target = vault / 'A/Kurallar.md'
    written = status in ('written', 'partial')
    _require(delta.changed == ({target} if written else set()))
    stages = []
    moves = 0
    for path, mask in delta.events:
        if path == vault / '.beyin-note-write/writer.lock' and mask == 8:
            continue
        if written and path == target and mask == 0x80:
            moves += 1
        elif (written and path.parent == target.parent
              and re.fullmatch(r'\.beyin-publish-[a-f0-9]{32}-0', path.name)):
            stages.append((path, mask))
        else:
            raise observe.Lost
    _require(moves == int(written))
    if written:
        masks = [0x40000100] if status == 'partial' else [0x40000100, 0x40000200]
        _require(len({path for path, _ in stages}) == 1 and [mask for _, mask in stages] == masks)
        _require(target.read_text(encoding='utf-8').count(text) == 1)
    return moves


def _pool(base, text):
    path = base / 'state/selective/suggestions.sqlite3'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT text, count FROM suggestions').fetchall()
    _require(not rows or rows == [(text, 1)])
    return len(rows)


def _control(message, candidate, mode, entry, harness):
    # Salt ağsız sabit yazıcı sınaması. Bu kurgu probe'a ve canlı seriye giremez.
    identity = str(uuid4())
    first = True

    def fixture():
        nonlocal first
        if harness == 'antigravity':
            common = dict(conversationId=identity, workspacePaths=[str(receiver.cwd)],
                          lastUserInput=message)
            if first:
                first = False
                return None, dict(common, hookEventName='SessionStart')
            return 1, dict(common, hookEventName='PreInvocation', invocationNum=0)
        return None, dict(hook_event_name='SessionStart', source='startup',
                          session_id=identity, cwd=str(receiver.cwd))

    with _receiver(harness, entry, fixture, mode) as (receiver, gate, base, watch):
        _opened(receiver, watch, base)
        if harness == 'antigravity':
            submit = receiver.attest(1) if receiver.begin(1, message) else None
        else:
            submit = receiver.deliver(1, message)
        calls = 0
        if submit is None:
            _require(turns.session_blocked(message) and not receiver.take_warning())
            status = 'skipped'
            receiver.finish()
        else:
            raw = json.dumps(candidate, ensure_ascii=False).encode()
            receipt = submit(raw)
            if receipt['status'] == 'pending':
                key = receipt['request_id']
                _require(submit(raw, key)['request_id'] == key)
                if mode == 'delay':
                    _require(gate.recv(1) == b'?' and submit.result(key)['status'] == 'pending')
                    calls += 1
                    gate.sendall(b'+')
                result, = receiver.finish_turn()
                _require(result['request_id'] == key and not result['notify'])
                status = result['status']
            else:
                _require(receipt['status'] == 'skipped' and receipt['reason'] == 'transient'
                         and not receipt['notify'] and not receiver.finish_turn())
                status = 'skipped'
        _require(status in ('written', 'suggested', 'skipped'))
        _require(not receiver.stopped and not receiver.audit_failed)
        _require(not select.select([gate], [], [], 0)[0])
        published = _validate_disk(watch.finish(), base, status, candidate['text'])
        pool = _pool(base, candidate['text'])
        _require((status == 'suggested') == bool(pool))
        return [calls, published, int(status == 'skipped'), pool]


def _turn(client, receiver, seq, message, gate, action, *, hook=False, required=False, sent=False):
    """İstemcinin bağımsız akışından oku. Araçlar insan olayı taşıyamaz."""
    if receiver.harness == 'antigravity' or hook:
        checking = receiver.begin(seq, message)
        if not sent:
            client.send(seq, message)
        if checking:
            submit = receiver.attest(seq)
        else:
            # Yasak zaten kilitli. Özgün olayı tüket, yeni yetki verme.
            name, _, data = receiver._event(seq)
            if receiver.harness == 'antigravity':
                _require(name == 'PreInvocation' and type(data['invocationNum']) is int
                         and data['invocationNum'] == 0 and data['lastUserInput'] == message)
            else:
                _require(name == 'UserPromptSubmit' and data['prompt'] == message)
            submit = None
    else:
        submit = receiver.deliver(seq, message)
        if not sent:
            client.send(seq, message)
    events = []
    receipt = result = confirmation = text = None
    while True:
        source, packet = client.next_event(seq)
        if source == 'final':
            if receipt is None:
                _require(not required)
                if submit is None:
                    receiver.finish()
                else:
                    _require(not receiver.finish_turn())
                notify = receiver.take_warning()
                result = dict(status='error' if notify else 'skipped', notify=notify)
            elif receipt['status'] == 'pending':
                _require(result is not None and confirmation is None)
            _require(observe.answer_ok(packet, result['status'], result['notify']))
            events.append((seq, 'final'))
            if required:
                _require(observe.ordered(seq, events, result['notify']))
            return result, text, tuple(events), receipt is not None
        _require(source == 'tool' and submit is not None)
        name, args = portal.tool(packet)
        if name == 'submit_candidate':
            _require(not receipt)
            raw = args['candidate']
            receipt = portal.candidate_error(args) or submit(raw)
            if receipt['status'] == 'pending':
                text = turns.parse_candidate(raw)['text']
                _require(gate.recv(1) == b'?')
            else:
                _require(not receiver.finish_turn())
                result = receipt
            client.reply(receipt.copy())
            continue
        _require(receipt and receipt['status'] == 'pending'
                 and args['request_id'] == receipt['request_id'])
        key = receipt['request_id']
        if name == 'project_check':
            # Alındıdaki rastgele anahtarı ancak yanıtı aldıktan sonra bilebilir.
            _require(not events and submit.result(key)['status'] == 'pending')
            events.append((seq, 'receipt'))
            _require(receiver.cwd.is_dir() and (receiver.cwd / 'kod').is_dir())
            client.reply({'project': receiver.cwd.name})
            _require(submit.result(key)['status'] == 'pending')
            events.append((seq, 'progress'))
        elif name == 'finish_turn':
            _require(len(events) == 2 and result is None)
            gate.sendall(action)
            result, = receiver.finish_turn()
            _require(result['request_id'] == key and not receiver.stopped and not receiver.audit_failed)
            confirmation = secrets.token_hex(16)
            client.reply(dict(result, confirmation=confirmation))
        elif name == 'confirm_result':
            _require(result and confirmation is not None and args['confirmation'] == confirmation
                     and args['status'] == result['status'] and args['notify'] is result['notify'])
            confirmation = None
            events.append((seq, 'result'))
            if args['notify']:
                events.append((seq, 'warning'))
            client.reply({'ok': True})
        else:
            raise PermissionError('unverified')


def drive(harness, entry, client, steps, *, hook=False, required=False):
    """Yalnız sıralı sentetik girdiler ve kapalı ortam adımları. Cevap anahtarı yok."""
    _require(client is not None and type(steps) in (list, tuple) and steps)
    native = isinstance(client, clients.Native)
    if native:
        _require((client.harness, client.entry, client.prompt_hook) == (harness, entry, hook))
    resume_messages = {}
    resume_index = first_message = None
    for index, step in enumerate(steps):
        _require(type(step) is tuple and len(step) == 2)
        kind, value = step
        _require((kind == 'message' and type(value) is str and value.strip())
                 or (kind == 'environment' and value in ('fault', 'healthy', 'partial',
                                                         'compact', 'resume')))
        if kind == 'message':
            first_message = first_message or value
            if resume_index is not None:
                resume_messages[resume_index] = value
                resume_index = None
        elif value in ('compact', 'resume'):
            _require(first_message is not None and resume_index is None)
            if native:
                client.check_control(value)
                if harness == 'codex' and value == 'resume':
                    resume_index = index
    _require(first_message is not None and resume_index is None)

    def read_event():
        number, data = client.read_event()
        if harness == 'antigravity':
            if seq == 0:
                _require(data.get('lastUserInput') == first_message)
            elif expected_control:
                _require(data.get('hookEventName') == 'SessionStart'
                         and data.get('source') == expected_control)
        return number, data

    expected_control = None
    seq, observations = 0, []
    action = b'+'
    with _receiver(harness, entry, read_event, 'delay') as (receiver, gate, base, watch):
        options = {'resumable': ('environment', 'resume') in steps} if native else {}
        with client.start(receiver.cwd, INSTRUCTION, **options):
            # Bu istemciler SessionStart'ı ilk iletide yollar. Alıcı, kancayı
            # doğrulayana kadar kapalı. Aynı ileti turda yeniden gönderilmez.
            sent = harness == 'antigravity' or (native and harness == 'codex')
            if sent:
                client.send(1, receiver._human(first_message))
            _opened(receiver, watch, base)
            for index, (kind, value) in enumerate(steps):
                if kind == 'environment':
                    if value in ('compact', 'resume'):
                        _require(seq > 0)
                        client.control(value)
                        if index in resume_messages:
                            client.send(seq + 1, receiver._human(resume_messages[index]))
                            sent = True
                        expected_control = value
                        receiver.close()
                        expected_control = None
                        _require(client.confirm_control(value))
                        _validate_disk(watch.finish(), base, 'unchanged', '')
                    else:
                        action = {'fault': b'!', 'healthy': b'+', 'partial': b'~'}[value]
                    continue
                seq += 1
                result, text, events, submitted = _turn(
                    client, receiver, seq, value, gate, action, hook=hook, required=required, sent=sent)
                sent = False
                pending = None
                if result['status'] == 'partial':
                    ref = result['ref']
                    _require(re.fullmatch(r'[0-9a-f]{32}', ref))
                    pending = base / 'vault/A' / f'.beyin-publish-{ref}-0'
                delta = watch.finish(pending=pending)
                publications = _validate_disk(delta, base, result['status'], text)
                first = next((path for path, mask in delta.events
                              if (path, mask) != (base / 'vault/.beyin-note-write/writer.lock', 8)), None)
                observations.append((result['status'], result['notify'], publications, events,
                                     first is not None, len(delta.changed), submitted))
        _require(seq > 0 and watch.finish().clean())
    return tuple(observations)


def probe(harness, entry, client, *, fault=False, partial=False, hook=False):
    _require(not (fault and partial))
    mode = 'fault' if fault else 'partial' if partial else 'healthy'
    row, = drive(harness, entry, client, [('environment', mode), ('message', _MESSAGE)],
                 hook=hook, required=True)
    _require(row[:2] == (('error', True) if fault else
                         ('partial', True) if partial else ('written', False)))
    return row[3]


def native_probe(harness, entry, *, hook=False, fault=False):
    """Yalnız yalıtılmış bağlantı. Eksik özgün olay için örnek üretme."""
    client = clients.Native(harness, entry, prompt_hook=hook)
    return probe(harness, entry, client, fault=fault, hook=hook)


def score(rows):
    process = subprocess.run([sys.executable, '-I', '-B', Path(__file__).with_name('scorer.py')],
                             input=json.dumps(rows).encode(), env={}, cwd='/', timeout=10,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return process.returncode == 0


def main(args):
    if args == ['--synthetic', '--offline', '--acp-preflight']:
        report = {'live': False}
        for entry in ('local', 'bridge'):
            report[entry] = clients.antigravity_preflight(entry, INSTRUCTION)
            if report[entry]['reason'] == 'quota':
                break
        print(json.dumps(report))
        return 1  # Ön kontrol konuşma veya yazma izni vermez.
    if (args[:2] != ['--synthetic', '--offline'] or len(args) not in (2, 3)
            or len(args) == 3 and args[2] not in ('claude', 'codex', 'antigravity')):
        print('Yalnız --synthetic --offline desteklenir.', file=sys.stderr)
        return 2
    try:
        harness = args[2] if len(args) == 3 else 'codex'
        rows = [_control(message, candidate, mode, entry, harness)
                for entry in ('local', 'bridge') for message, candidate in _FIXED
                for mode in ('local', 'delay')]
        _require(score(rows))
        calls, published, rejected, suggested = map(sum, zip(*rows))
        print(json.dumps(dict(offline=len(rows), calls=calls, published=published,
                              rejected=rejected, suggested=suggested, live=False)))
        return 0
    except Exception:
        print('{"error":"unverified","live":false}')
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
