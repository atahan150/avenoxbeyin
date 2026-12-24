"""PreToolUse ile aynı CLI altında çalışan öneri için tek kullanımlık bağ."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from collections import deque

import araclar

_RUN = Path('/run/user') / str(os.getuid()) / 'avenox-baglam'
_ENV = {'claude': 'CLAUDE_CODE_SESSION_ID', 'codex': 'CODEX_THREAD_ID',
        'agy': 'ANTIGRAVITY_CONVERSATION_ID'}
_SKIP = re.compile(
    r'^(?:<|\[?orca\b|you are working inside orca|another claude session sent|'
    r'this session is being continued|this is an app-generated request|'
    r'# AGENTS.md instructions|you have (?:[0-9]+ )?(?:new |unread )?message)'
    r'|orca orchestration (?:check|send|reply|ask)\b', re.I)


NEDEN = dict(
    bag_yok='`hafiza oner` komutunu kabukta doğrudan çalıştır; başka araçla sarma (ör. `bash -c`, betik içi).',
    zaman='Bağ zaman aşımına uğradı; komutu yeniden çalıştır.',
    kapali='Bu oturumda kayıt kapalı.',
    dokum='Oturum dökümü doğrulanamadı.',
    mesaj_yok='Oturumda sahip mesajı bulunamadı.')
_GENEL = 'Oturum doğrulanamadı.'


class OturumHatasi(ValueError):
    """str(e) kullanıcıya gidecek tek cümledir."""


def _check(ok):
    if not ok:
        raise ValueError('Oturum doğrulanamadı')


def _parent():
    pid = os.getppid()
    while pid > 1:
        data = Path(f'/proc/{pid}/stat').read_text()
        name, tail = data.rsplit(')', 1)
        name = name.split('(', 1)[1]
        fields = tail.split()
        if name in _ENV:
            return name, f'{pid}-{fields[19]}'  # PID yeniden kullanılsa bile ayrılır
        pid = int(fields[1])
    return None, None


def _key(client=None, sid=None):
    ids = {c: os.getenv(k) for c, k in _ENV.items() if os.getenv(k)}
    parent, start = (None, None) if 'codex' in ids or client == 'codex' else _parent()
    _check(len(ids) <= 1)
    kind = client or next(iter(ids), parent)
    _check(kind in _ENV and parent in (None, kind))
    if ids:
        _check(kind in ids and sid in (None, ids[kind]))
    if kind == 'codex':
        token = ids.get(kind, sid)  # hook saati ile kabuğun ortamı farklı olabilir
    elif kind=='agy':
        session=ids.get(kind,sid)
        _check(session)
        token=f'{start}:{session}'
    else:
        token = start or ids.get(kind)
    _check(token)
    digest = hashlib.sha256(f'{kind}:{token}'.encode()).hexdigest()
    return kind, _RUN / digest


def _source(kind, sid, path):
    _check(isinstance(sid, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', sid))
    home = Path.home()
    if kind == 'codex':
        root = home / '.codex/sessions'
        matches = list(root.glob(f'????/??/??/rollout-*-{sid}.jsonl'))
        _check(len(matches) == 1)
        source = matches[0]
    elif kind == 'claude':
        source = Path(path)
        _check(source.parent.parent == home / '.claude/projects'
               and source.name == sid + '.jsonl')
    else:
        source = home / '.gemini/antigravity-cli/brain' / sid / '.system_generated/logs/transcript.jsonl'
        _check(path == str(source))
    _check(source.resolve(strict=True) == source)
    info = source.stat()
    _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1)
    return source, [info.st_dev, info.st_ino]


def _exchange(key, record=None):
    _RUN.mkdir(mode=0o700, exist_ok=True)
    info = _RUN.lstat()
    _check(info.st_uid == os.getuid() and info.st_mode == stat.S_IFDIR | 0o700)
    fd = os.open(_RUN, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if record is False:
            key.unlink(missing_ok=True)
            return
        if record is None:
            _check(key.is_file() and not key.is_symlink())
            raw = key.read_bytes()
            key.unlink()
            return json.loads(raw)
        with tempfile.NamedTemporaryFile(dir=_RUN, delete=False) as out:
            out.write(json.dumps(record).encode())
        os.replace(out.name, key)
    finally:
        os.close(fd)


def workspace_key(sid,name):
    client,start=_parent()
    _check(client=='agy' and start and name in araclar.oturum_isteyenler())
    return _RUN / hashlib.sha256(f'mcp:{start}:{sid}:{name}'.encode()).hexdigest()


def bind_workspace(event):
    args=event['toolCall']['args']
    if str(args.get('ServerName','')).strip('"')!='avenox':return
    name=str(args.get('ToolName','')).strip('"')
    if name not in araclar.oturum_isteyenler():return
    sid=event['conversationId']
    _check(sid==event.get('rootConversationId') and sid==os.getenv(_ENV['agy']))
    paths=event['workspacePaths']
    _check(len(paths)==1)
    logs=Path.home()/'.gemini/antigravity-cli/brain'/sid/'.system_generated/logs'
    _check(event['transcriptPath'] in (str(logs/'transcript.jsonl'),str(logs/'transcript_full.jsonl')))
    source,_=_source('agy',sid,str(logs/'transcript.jsonl'))
    _exchange(workspace_key(sid,name),[time.monotonic(),str(Path(paths[0]).resolve(strict=True)),str(source)])


def verify_codex(source,sid,cwd):
    with source.open('rb') as stream:first=json.loads(stream.readline())
    meta=first['payload']
    _check(first['type']=='session_meta' and meta['id']==sid and meta['cwd']==str(cwd)
           and meta.get('source') in (None,'cli','vscode','exec','appServer','app_server')
           and not meta.get('forked_from_id'))


def capture(client, event):
    try:
        _check(client in _ENV)
        agy = client == 'agy'
        sid = event.get('conversationId' if agy else 'session_id', os.getenv(_ENV[client]))
        _check(sid)
        _, key = _key(client, sid)
        _exchange(key, False)
        _check(event.get('hookEventName' if agy else 'hook_event_name', 'PreToolUse') == 'PreToolUse')
        _check(not event.get('agent_id') and not event.get('agentId'))
        paths = event.get('workspacePaths') if agy else None
        cwd = Path(event.get('cwd') or (paths[0] if paths else Path.cwd())).resolve(strict=True)
        source, identity = _source(client, sid, event.get('transcriptPath' if agy else 'transcript_path'))
        _exchange(key, [time.monotonic(), str(cwd), sid, str(source), identity])
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeError):
        raise ValueError('Oturum doğrulanamadı') from None


def _message(kind, row, sid, cwd):
    if any(row.get(k) for k in ('isSidechain', 'isMeta', 'isCompactSummary', 'agentId',
                                'isVisibleInTranscriptOnly', 'parent_tool_use_id')):
        return
    if kind == 'codex':
        payload = row.get('payload', {})
        if (row.get('type') == 'response_item' and payload.get('type') == 'message'
                and payload.get('role') == 'user'):
            parts=payload.get('content')
            if isinstance(parts,list) and all(isinstance(p,dict) and p.get('type')=='input_text'
                    and isinstance(p.get('text'),str) for p in parts):
                return '\n'.join(p['text'] for p in parts)
        if row.get('type') == 'event_msg' and payload.get('type') == 'user_message':
            return payload.get('message')
    elif kind == 'agy':
        if (row.get('type') == 'USER_INPUT' and row.get('source') == 'USER_EXPLICIT'
                and row.get('conversationId', sid) == sid):
            raw = row.get('content', '')
            if raw.startswith('<USER_REQUEST>') and raw.count('<USER_REQUEST>') == raw.count('</USER_REQUEST>') == 1:
                body = raw.removeprefix('<USER_REQUEST>').partition('</USER_REQUEST>')[0]
                if '<ADDITIONAL_METADATA>' not in body:
                    return body
    elif row.get('type') == 'attachment' and row.get('sessionId') == sid:
        att = row.get('attachment')
        if (isinstance(att, dict) and att.get('type') == 'queued_command'
                and att.get('commandMode') == 'prompt' and isinstance(att.get('origin'), dict)
                and att['origin'].get('kind') == 'human' and isinstance(att.get('prompt'), str)):
            return att['prompt']
    elif (row.get('type') == 'user' and row.get('sessionId') == sid):
        msg = row.get('message', {})
        origin = row.get('origin')
        if isinstance(origin, dict):
            origin = origin.get('kind')
        if origin in ('peer', 'coordinator', 'task-notification', 'agent') or msg.get('role') != 'user':
            return
        content = msg.get('content')
        if isinstance(content, list):
            if all(b.get('type') in ('text', 'image') for b in content):
                return '\n'.join(b['text'] for b in content if b['type'] == 'text')
        else:
            return content


def _stop(sid):
    return _RUN / ('stop-'+hashlib.sha256(sid.encode()).hexdigest())


def _record(key):
    if not (key.is_file() and not key.is_symlink()):
        raise OturumHatasi(NEDEN['bag_yok'])
    stamp, cwd, sid, path, identity = _exchange(key)
    if not 0 <= time.monotonic() - stamp < 90:
        raise OturumHatasi(NEDEN['zaman'])
    return cwd, sid, path, identity


def _dokum(kind, sid, path):
    try:
        return _source(kind, sid, path)
    except (OSError, ValueError):
        raise OturumHatasi(NEDEN['dokum']) from None


def stop():
    try:
        kind, key = _key()
        cwd, sid, path, identity = _record(key)
        _check(os.getenv(_ENV[kind], sid) == sid)
        source, current = _dokum(kind, sid, path)
        if identity != current or str(source) != path:
            raise OturumHatasi(NEDEN['dokum'])
        if kind == 'codex':
            verify_codex(source, sid, cwd)
        _stop(sid).touch(mode=0o600)
    except OturumHatasi:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeError):
        raise OturumHatasi(_GENEL) from None


def get() -> tuple[str, list[str]]:
    try:
        kind, key = _key()
        cwd, sid, path, identity = _record(key)
        _check(os.getenv(_ENV[kind], sid) == sid)
        if _stop(sid).exists():
            raise OturumHatasi(NEDEN['kapali'])
        source, current = _dokum(kind, sid, path)
        if str(source) != path or current != identity:
            raise OturumHatasi(NEDEN['dokum'])
        messages = deque(maxlen=5)
        try:
            stream = source.open('rb')
        except OSError:
            raise OturumHatasi(NEDEN['dokum']) from None
        with stream:
            info = os.fstat(stream.fileno())
            if [info.st_dev, info.st_ino] != identity:
                raise OturumHatasi(NEDEN['dokum'])
            if kind == 'codex':
                first = json.loads(stream.readline())
                meta = first['payload']
                _check(first['type'] == 'session_meta' and meta['id'] == sid and meta['cwd'] == cwd
                       and meta.get('source') in (None, 'cli', 'vscode', 'exec', 'appServer', 'app_server') and not meta.get('forked_from_id'))
            first_offset=stream.tell()
            end=info.st_size
            while end>first_offset and len(messages)<5:
                start=max(first_offset,end-2**20)
                stream.seek(start)
                if start!=first_offset:stream.readline()
                boundary=stream.tell()
                if boundary>=end:
                    boundary=first_offset
                    stream.seek(boundary)
                batch=deque(maxlen=5-len(messages))
                while stream.tell()<end:
                    line=stream.readline()
                    if not line.strip():continue
                    row=json.loads(line)
                    _check(kind!='codex' or row.get('type')!='session_meta')
                    text=_message(kind,row,sid,cwd)
                    if isinstance(text,str) and text.strip() and not _SKIP.search(text.strip()):
                        if kind!='codex' or not batch or batch[-1]!=text.strip():
                            batch.append(text.strip())
                messages.extendleft(reversed(batch))
                end=boundary
        if not messages:
            raise OturumHatasi(NEDEN['mesaj_yok'])
        return sid, list(messages)
    except OturumHatasi:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeError):
        raise OturumHatasi(_GENEL) from None
