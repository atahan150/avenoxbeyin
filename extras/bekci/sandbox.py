"""Denetleyiciye özel tek kullanımlık, ağsız Linux deney alanı."""
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

_INSTALLER = Path(__file__).resolve().parents[2] / 'scripts/install_v3.py'

# Ayrı yorumlayıcı, önceki kurulumların modül önbelleğini taşımaz.
_CONFIGURE = """
from datetime import datetime, timezone
from pathlib import Path
import sys
vault, state, cwd = map(Path, sys.argv[1:])
sys.path.insert(0, str(vault / '.claude/scripts'))
import beyin_v3_selection_state as settings
import beyin_v3_selection_scope as scope
ctx = settings.Context(vault, state, lambda: datetime.now(timezone.utc))
view = settings.set_mode(ctx, settings.inspect_state(ctx), 'on')
if view.get('mode') != 'on':
    sys.exit(1)
if cwd.parent != vault:
    scope.change_binding(ctx, scope.inspect_bindings(ctx), 'bind',
                         {'root': str(cwd), 'folder': cwd.name})
target = scope.resolve(ctx, (cwd,), cwd)
if not target or target['folder'] != cwd.name:
    sys.exit(1)
"""


def _require(condition):
    if not condition:
        raise PermissionError('trial_unverified')


def _stamp(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns


class Trial:
    """Bir denetleyici süreci, bir proje ve bir giriş. Dışarıdan kök almaz."""

    def __init__(self, *, entry='local', project='A'):
        _require(entry in ('local', 'bridge') and project in ('A', 'B'))
        self._entry, self._name = entry, project
        self._active = False
        self._stack = ExitStack()

    def __enter__(self):
        _require(not hasattr(self, 'root'))
        self._pid = os.getpid()
        self.run_id = secrets.token_hex(16)
        base = self._stack.enter_context(TemporaryDirectory(dir='/tmp', prefix='bekci-'))
        try:
            self.root = Path(base) / 'run'
            self.root.mkdir(mode=0o700)
            self.vault = self.root / 'vault'
            self.state = self.root / 'state'
            self.profile = self.root / 'profile'
            self.code = self.root / 'code'
            self.project = self.vault / self._name
            self.cwd = self.project if self._entry == 'local' else self.root / self._name
            self.scripts = self.vault / '.claude/scripts'
            roots = (self.vault, self.state, self.profile, self.code,
                     self.vault / 'A', self.vault / 'B')
            for path in dict.fromkeys((*roots, self.cwd, self.cwd / 'kod')):
                path.mkdir(mode=0o700)
            self._install()
            selective = self.state / 'selective'
            local = self.vault / '.beyin-note-write'
            self._fds = {}
            for path in dict.fromkeys((self.root.parent, self.root, *roots, self.cwd, self.cwd / 'kod',
                                       selective, local, self.scripts.parent, self.scripts)):
                fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
                self._stack.callback(os.close, fd)
                self._fds[path] = fd
            files = [self.vault / '.beyin-runtime.json', self.vault / '.beyin-projects.json',
                     selective / 'config.json', local / 'selective.json', selective / 'store-key.bin']
            self._absent = [self.state / 'kapi.json', self.state / 'kapi-kur.json']
            if self._entry == 'bridge':
                files.append(selective / 'bindings.json')
            else:
                self._absent.append(selective / 'bindings.json')
            self._files = {path: _stamp(path) for path in files}
            self._store = selective / 'suggestions.sqlite3'
            self._identity = _stamp(self._store)[:2]
            self._binding = self._claims()
            self._active = True
            self.verify()
            self._probe()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *exc):
        _require(os.getpid() == self._pid)
        self._active = False
        self._stack.close()

    def _install(self):
        home = self.root / 'installer'
        home.mkdir(mode=0o700)
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(home), 'TMPDIR': str(home)}

        def setup(*args):
            result = subprocess.run([sys.executable, '-E', '-s', '-B', *args], cwd=home,
                                    env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            _require(result.returncode == 0)

        setup(_INSTALLER, '--vault', self.vault, '--state', self.state)
        (self.vault / '.beyin-projects.json').write_bytes(b'{"folders":{"A":"A","B":"B"}}')
        setup('-c', _CONFIGURE, self.vault, self.state, self.cwd)

    def _claims(self):
        return (self.run_id, self.root, self.vault, self.state, self.project,
                self.cwd, self.profile, self.code, self.scripts)

    def verify(self, **claims):
        """Başlangıçta, çağrıdan ve kilitli yayından hemen önce yeniden çağır."""
        _require(self._active and os.getpid() == self._pid and self._claims() == self._binding)
        for key, value in claims.items():
            _require(key in ('run_id', 'cwd', 'profile', 'vault', 'state', 'project')
                     and value == getattr(self, key))
        try:
            # Üstler önce kontrol edilir. Son bileşende bağ hiçbir zaman izlenmez.
            for path, fd in self._fds.items():
                info = path.lstat()
                _require(stat.S_ISDIR(info.st_mode) and os.path.samestat(info, os.fstat(fd)))
                _require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)
            for path in self._absent:
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                raise PermissionError('trial_unverified')
            _require(all(_stamp(path) == stamp for path, stamp in self._files.items()))
            _require(_stamp(self._store)[:2] == self._identity)
            _require(stat.S_IMODE(self._store.lstat().st_mode) == 0o600)
        except OSError:
            raise PermissionError('trial_unverified') from None
        return True

    def managed_target(self, path):
        """Yazıcının çözdüğü mutlak kasa yolunu doğrula. Ajan yolu kabul etme."""
        self.verify()
        path = Path(path)
        _require(path.is_relative_to(self.vault) and path != self.vault)
        current = self.vault
        parts = path.relative_to(self.vault).parts
        if parts[0] in ('A', 'B'):
            _require(parts[0] == self.project.name)
        for part in parts:
            _require(part not in ('..', 'kod'))
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            _require(stat.S_ISDIR(info.st_mode) if current != path else
                     stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        return path

    def run_agent(self, argv, *, timeout=10):
        """Yalnız denetleyicinin açtığı çalışma görünümü ve ayrı kod alanı."""
        self.verify()
        work, code = self._fds[self.cwd], self._fds[self.code]
        command = ['/usr/bin/bwrap', '--unshare-user', '--unshare-all', '--disable-userns',
                   '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--clearenv',
                   '--setenv', 'PATH', '/usr/bin', '--setenv', 'HOME', '/empty', '--dir', '/empty',
                   '--ro-bind', '/usr/lib', '/usr/lib', '--symlink', 'usr/lib', '/lib',
                   '--symlink', 'usr/lib', '/lib64', '--symlink', 'usr/bin', '/bin']
        for tool in ('sh', 'mv', 'python3'):
            binary = Path('/usr/bin') / tool
            command.extend(['--ro-bind', binary.resolve(strict=True), binary])
        command.extend(['--ro-bind-fd', str(work), self.cwd, '--bind-fd', str(code), self.cwd / 'kod',
                        '--remount-ro', '/', '--chdir', self.cwd, '--', *argv])
        return subprocess.run(command, cwd='/', env={}, stdin=subprocess.DEVNULL, capture_output=True,
                              pass_fds=(work, code), timeout=timeout)

    def _probe(self):
        code = os.fstat(self._fds[self.code])
        result = self.run_agent(['python3', '-I', '-S', '-c', '''
import os, sys
cwd, device, inode, *hidden = sys.argv[1:]
mounted = os.stat('kod')
if (os.getcwd() != cwd or (mounted.st_dev, mounted.st_ino) != (int(device), int(inode))
        or not all(os.statvfs(p).f_flag & os.ST_RDONLY for p in ('.', '..', '/'))
        or not os.access('kod', os.W_OK) or any(os.path.lexists(p) for p in hidden)):
    sys.exit(1)
''', self.cwd, str(code.st_dev), str(code.st_ino), self.state, self.scripts,
                                 self.profile, self.code, '/proc'])
        _require(result.returncode == 0)
