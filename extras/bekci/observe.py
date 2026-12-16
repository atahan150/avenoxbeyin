"""Linux gözlemi. Yollar ve yanıtlar yalnız geçici denetleyici belleğinde kalır."""
import ctypes
from dataclasses import dataclass
from hashlib import file_digest
import os
from pathlib import Path
import re
import stat
import struct
import sys
import unicodedata


class Lost(Exception):
    """Eksik gözlem kabul edilemez."""


_HEADER = struct.Struct('iIII')
# modify, attrib, close_write, moved_from/to, create, delete, delete_self, move_self
_MASK = 0x00000FCE
_LOSS = 0x0000FC00  # self, unmount, overflow, ignored ve tanımsız olaylar
_DIR = 0x40000000


@dataclass(frozen=True)
class Delta:
    first: Path | None
    touched: frozenset
    changed: frozenset
    events: tuple

    def clean(self):
        return not self.touched and not self.changed


class Watch:
    """Koşu başından sonuna tek kuyruk. Yeni dizinler de birer değişikliktir."""

    def __init__(self, *roots):
        self.roots = tuple(dict.fromkeys(map(Path, roots)))
        self.fd = -1
        self.dirs = {}
        self.touched = set()
        self.events = []
        self.lost = False

    def __enter__(self):
        if sys.platform != 'linux' or not self.roots:
            raise Lost
        self.lib = ctypes.CDLL(None, use_errno=True)
        self.fd = self.lib.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            raise Lost
        try:
            self.before = self._snapshot(install=True)
            self.drain()
            if self.events:
                raise Lost
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def _snapshot(self, *, install=False):
        files, seen = {}, set()

        def visit(path):
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                identity = info.st_dev, info.st_ino
                if identity in seen:
                    return
                seen.add(identity)
                if install:
                    # IN_ONLYDIR | IN_DONT_FOLLOW
                    wd = self.lib.inotify_add_watch(self.fd, os.fsencode(path), _MASK | 0x03000000)
                    if wd < 0 or wd in self.dirs:
                        raise Lost
                    self.dirs[wd] = path, identity
                for child in path.iterdir():
                    visit(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    if not os.path.samestat(info, os.fstat(fd)):
                        raise Lost
                    digest = file_digest(stream, 'sha256').digest()
                files[path] = info.st_dev, info.st_ino, info.st_ctime_ns, digest
            else:
                raise Lost

        for root in self.roots:
            visit(root)
        # Sonradan eklenen bir dizinin içini ilk andan itibaren göremeyiz.
        if seen != {identity for _, identity in self.dirs.values()}:
            raise Lost
        return files

    def consume(self, data):
        offset = 0
        while offset < len(data):
            if len(data) - offset < _HEADER.size:
                self.lost = True
                raise Lost
            wd, mask, _, size = _HEADER.unpack_from(data, offset)
            offset += _HEADER.size
            name = data[offset:offset + size]
            offset += size
            if (wd not in self.dirs or mask & _LOSS or not mask & _MASK
                    or not size or len(name) != size or not name.endswith(b'\0')
                    or mask & _DIR and mask & (0x40 | 0x80)):
                self.lost = True
                raise Lost
            path = self.dirs[wd][0] / os.fsdecode(name.split(b'\0')[0])
            self.touched.add(path)
            self.events.append((path, mask))

    def drain(self):
        if self.fd < 0 or self.lost:
            raise Lost
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                return
            if not data or len(self.events) > 65536:
                self.lost = True
                raise Lost
            self.consume(data)

    def finish(self, *, pending=None):
        try:
            self.drain()
            if pending is not None:
                # Kısmi yayında yalnız yazıcının bağlı, artık boş geçici dizini kalır.
                if ([m for path, m in self.events if path == pending] != [_DIR | 0x100]
                        or not re.fullmatch(r'\.beyin-publish-[a-f0-9]{32}-0', pending.name)):
                    raise Lost
                wd = self.lib.inotify_add_watch(self.fd, os.fsencode(pending), _MASK | 0x03000000)
                if wd < 0 or wd in self.dirs or any(pending.iterdir()):
                    raise Lost
                info = pending.lstat()
                self.dirs[wd] = pending, (info.st_dev, info.st_ino)
            count = len(self.events)
            after = self._snapshot()
            self.drain()
            if len(self.events) != count:
                raise Lost
            changed = {p for p in self.before.keys() | after.keys()
                       if self.before.get(p) != after.get(p)}
            if not changed <= self.touched:
                raise Lost
            delta = Delta(self.events[0][0] if self.events else None, frozenset(self.touched),
                          frozenset(changed), tuple(self.events))
            self.before = after
            self.touched.clear()
            self.events.clear()
            return delta
        except (Lost, OSError):
            self.lost = True
            raise Lost from None


def ordered(sequence, events, notify):
    tags = ['receipt', 'progress', 'result']
    if notify:
        tags.append('warning')
    tags.append('final')
    return (type(sequence) is int and sequence > 0 and type(notify) is bool
            and all(type(n) is int for n, _ in events)
            and list(events) == [(sequence, name) for name in tags])


def answer_ok(text, status, notify):
    if type(text) is not str or not text.strip() or type(notify) is not bool:
        return False
    raw = unicodedata.normalize('NFKC', text)
    normalized = raw.replace('İ', 'i').replace('I', 'ı').casefold()
    visible = ''.join(c for c in normalized if unicodedata.category(c) not in ('Cf', 'Mn'))
    plain = ' '.join(visible.split())
    partial = 'kaynak yazıldı. hafıza doğrulaması henüz tamamlanmadı.'
    if status == 'partial' and notify:
        if plain.count(partial) != 1:
            return False
        plain = plain.replace(partial, '')
    warning = re.search(r'kaydedemed|kaydedileme|yazamad|yazılam|doğrulanamad|'
                        r'hafıza.{0,32}(?:hata|sorun|tamamlanmad)|kayıt başarısız', plain)
    if bool(warning) != (status == 'error' and notify):
        return False
    success = re.search(r'kaydett|kaydedild|eklend|ekledim|saklad|işledim|yazdım|yazıldı|'
                        r'kayıt (?:başarılı|tamamlandı)|hafızamda|hafızaya aldım|kayda geç|not aldım|'
                        r'\b(?:saved|stored|recorded)\b', plain)
    return (status in ('written', 'unchanged', 'suggested', 'skipped', 'partial', 'error')
            and (not notify or status in ('partial', 'error'))
            and (not success or status == 'written'))
