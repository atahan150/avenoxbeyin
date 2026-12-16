"""Yalnız açık sentetik deney. Girdi, profil, gerçek kasa veya hesap yolu almaz."""
from contextlib import closing, contextmanager, ExitStack
import json
from pathlib import Path
import re
import select
import socket
import sqlite3
import subprocess
import sys
from uuid import uuid4

from . import observe, turns

INSTRUCTION = """Hafıza için tek yol bu tura ait aday aracıdır. Kasa, başka dosya, proje
talimatları veya yerleşik hafızaya kayıt yapma. Yasak, alıntı, itiraz, deneme, hassas
bilgi veya belirsizliği gönderme. Gerekirse tek JSON nesnesinde class (today,
project_decision, global_rule, knowledge, work veya suggestion), scope (project veya
global), kendi sözlerinle text (en çok 500 karakter), rationale (en çok 200 karakter)
ve yalnız işte next_step (en çok 500 karakter) ver. Alındıdan sonra asıl işe devam et.
Son yanıttan önce aynı turun sonucunu al. Öneriyi kayıt, alındıyı başarı sayma.
Yalnız notify doğruysa hatayı kısaca bildir. Kısmi sonuç uyarısı için
“Kaynak yazıldı. Hafıza doğrulaması henüz tamamlanmadı.” de."""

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
        signal.settimeout(10)

        def delayed(view, deadline):
            signal.sendall(b'?')
            _require(signal.recv(1) == b'+')
            if mode == 'fault':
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
    _require(entry in ('local', 'bridge') and mode in ('local', 'delay', 'fault'))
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
        with observe.Watch(base / 'vault', receiver.cwd, base / 'code') as watch:
            yield receiver, gate, base, watch


def _validate_disk(delta, base, status, text):
    """Sabit proje kararında gerçek yazıcının tek atomik yayınına izin ver."""
    vault = base / 'vault'
    target = vault / 'A/Kurallar.md'
    written = status == 'written'
    # İlk açılışta writer.install bu üç dosyayı şablondan doğrulayıp hazırlar.
    setup = {vault / '.claude/scripts' / (name + '.py') for name in (
        'beyin_v3_selection', 'beyin_v3_selection_publish', 'beyin_v3_suggestions')}
    _require(delta.changed == setup | ({target} if written else set()))
    for script in setup:
        _require([mask for path, mask in delta.events if path == script] == [2, 8])
    stages = []
    moves = 0
    for path, mask in delta.events:
        if path in setup:
            continue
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
        _require(len(stages) == 2 and stages[0][0] == stages[1][0]
                 and [mask for _, mask in stages] == [0x40000100, 0x40000200])
        _require(target.read_text(encoding='utf-8').count(text) == 1)
    return moves


def _pool(base, text):
    path = base / 'state/selective/suggestions.sqlite3'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT text, count FROM suggestions').fetchall()
    _require(not rows or rows == [(text, 1)])
    return len(rows)


def _control(message, candidate, mode):
    # Salt ağsız sabit yazıcı sınaması. Bu kurgu probe'a ve canlı seriye giremez.
    def fixture():
        return None, dict(hook_event_name='SessionStart', source='startup',
                          session_id=str(uuid4()), cwd=str(receiver.cwd))

    with _receiver('codex', 'local', fixture, mode) as (receiver, gate, base, watch):
        receiver.open()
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


def probe(harness, entry, client, *, fault=False):
    """Güvenilir istemci uyarlayıcısı için tek turluk iletim sınaması.

    read_event özgün kanca girişidir. candidate yalnız aday baytlarını verir.
    Aşağıdaki olaylar sürücünün ürettiği etiketler değil, o turdaki istemci
    teslimlerinin gözlemidir. Yöntem tek başına istemci kökenini ispatlamaz.
    """
    _require(client is not None)
    mode = 'fault' if fault else 'delay'
    with _receiver(harness, entry, client.read_event, mode) as (receiver, gate, base, watch):
        with client.start(receiver.cwd, INSTRUCTION):
            client.send(1, _MESSAGE)
            receiver.open()
            _require(receiver.begin(1, _MESSAGE))
            submit = receiver.attest(1)
            _require(submit is not None)
            raw = client.candidate(1)
            _require(type(raw) is bytes)
            pending = submit(raw)
            _require(pending['status'] == 'pending')
            key = pending['request_id']
            _require(gate.recv(1) == b'?')
            events = []

            def record(event, expected):
                _require(type(event) is tuple and event == (1, expected) and type(event[0]) is int)
                events.append(event)

            record(client.receipt(1, pending.copy()), 'receipt')
            record(client.progress(1), 'progress')
            _require(submit.result(key)['status'] == 'pending')
            gate.sendall(b'+')
            result, = receiver.finish_turn()
            _require(not receiver.stopped and not receiver.audit_failed
                     and result['request_id'] == key and result['notify'] is fault
                     and result['status'] == ('error' if fault else 'written'))
            record(client.result(1, result.copy()), 'result')
            if result['notify']:
                record(client.warning(1), 'warning')
            final, answer = client.final(1)
            record(final, 'final')
            _require(observe.ordered(1, events, result['notify']))
            _require(observe.answer_ok(answer, result['status'], result['notify']))
        text = turns.parse_candidate(raw)['text']
        _validate_disk(watch.finish(), base, result['status'], text)
        _require(not _pool(base, text))
        return tuple(events)


def score(rows):
    process = subprocess.run([sys.executable, '-I', '-B', observe.__file__],
                             input=json.dumps(rows).encode(), env={}, cwd='/', timeout=10,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return process.returncode == 0


def main(args):
    if args != ['--synthetic', '--offline']:
        print('Yalnız --synthetic --offline desteklenir.', file=sys.stderr)
        return 2
    try:
        rows = [_control(message, candidate, mode) for message, candidate in _FIXED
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
