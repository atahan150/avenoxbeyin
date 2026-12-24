"""Koşu ömrüyle sınırlı, içeriksiz değerlendirme günlüğü."""
import json
import os
import stat
from threading import Lock
from uuid import UUID


class Audit:
    def __init__(self, trial):
        self.trial = trial
        self.path = trial.root / 'audit.jsonl'
        self.lock = Lock()
        self.identity = None

    def start(self, key):
        self._append(key, 'pending', 'pending')

    def finish(self, key, result):
        self._append(key, result['status'], result['reason'])

    def _append(self, key, status, reason):
        from beyin_v3_selection_result import _REASONS
        if (UUID(key).version != 7 or str(UUID(key)) != key or
                (status, reason) != ('pending', 'pending') and reason not in _REASONS.get(status, ())):
            raise ValueError
        record = dict(request_id=key, status=status, reason=reason,
                      written=status in ('written', 'suggested', 'partial'))
        data = (json.dumps(record, separators=(',', ':')) + '\n').encode('ascii')
        with self.lock:
            self.trial.verify()
            flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
            if self.identity is None:
                flags |= os.O_CREAT | os.O_EXCL
            fd = os.open(self.path, flags, 0o600)
            try:
                info = os.fstat(fd)
                identity = info.st_dev, info.st_ino
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or self.identity not in (None, identity)):
                    raise OSError
                self.identity = identity
                if os.write(fd, data) != len(data):
                    raise OSError
                os.fsync(fd)
            finally:
                os.close(fd)
