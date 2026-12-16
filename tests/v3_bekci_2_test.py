"""Ağsız Linux sınaması. Python dosya işlemleri istemci kabulü sayılmaz."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from subprocess import CompletedProcess

from tests.v3_package_helpers import inherited_env


@unittest.skipUnless(sys.platform == 'linux', 'Linux deney alanı')
class SandboxTest(unittest.TestCase):
    def setUp(self):
        from extras.bekci.sandbox import Trial
        self.Trial = Trial

    def denied(self, trial, **claims):
        model, publish = Mock(), Mock()
        with self.assertRaises(PermissionError):
            trial.verify(**claims)
            model()
            publish()
        model.assert_not_called()
        publish.assert_not_called()
        with self.assertRaises(PermissionError):
            trial.run_agent(['sh', '-c', 'exit 0'])

    def test_lifetime_private_roots_and_process(self):
        with self.Trial() as t:
            self.assertEqual(t.cwd, t.project)
            self.assertEqual(t.project, t.vault / 'A')
            self.assertTrue(t.verify(run_id=t.run_id, cwd=t.cwd, profile=t.profile))
            for root in (t.root, t.vault, t.state, t.project, t.profile, t.code):
                self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            self.assertFalse(t.code.is_relative_to(t.vault))
            for claims in (dict(run_id='other'), dict(cwd=t.vault / 'B'),
                           dict(profile=t.state), dict(cwd=Path('A'))):
                with self.assertRaises(PermissionError):
                    t.verify(**claims)
            pid = os.fork()
            if not pid:
                try:
                    t.verify()
                except PermissionError:
                    os._exit(0)
                os._exit(1)
            self.assertEqual(os.waitpid(pid, 0)[1], 0)
        self.assertFalse(t.root.exists())
        self.denied(t)

    def test_failed_probe_stops_and_cleans(self):
        trial = self.Trial(project='B')
        with patch.object(trial, 'run_agent', return_value=CompletedProcess([], 1)):
            with self.assertRaises(PermissionError), trial:
                self.fail('unverified trial')
        self.assertFalse(trial.root.exists())

    def test_same_name_replacement_symlink_missing_and_permissions(self):
        with self.Trial() as t:
            for path in (t.project, t.profile, t.state, t.vault, t.code, t.project / 'kod', t.root):
                with self.subTest(name=path.name):
                    saved = path.with_suffix('.saved')
                    path.rename(saved)
                    self.denied(t)
                    path.mkdir(mode=0o700)
                    self.denied(t)
                    path.rmdir()
                    path.symlink_to(saved)
                    self.denied(t)
                    path.unlink()
                    saved.rename(path)
                    self.assertTrue(t.verify())
            (t.state / 'kapi.json').write_bytes(b'{}')
            self.denied(t)
            (t.state / 'kapi.json').unlink()
            t.profile.chmod(0o755)
            self.denied(t)

    def test_missing_binding_bad_configuration(self):
        for name in ('config', 'marker', 'projects', 'bindings', 'runtime'):
            with self.subTest(name=name), self.Trial(entry='bridge') as t:
                path = {'config': t.state / 'selective/config.json',
                        'marker': t.vault / '.beyin-note-write/selective.json',
                        'projects': t.vault / '.beyin-projects.json',
                        'bindings': t.state / 'selective/bindings.json',
                        'runtime': t.vault / '.beyin-runtime.json'}[name]
                self.assertTrue(path.is_file())
                if name == 'bindings':
                    path.unlink()
                else:
                    path.write_bytes(b'{}')
                self.denied(t)

    def test_managed_target_no_code_or_alias(self):
        with self.Trial() as t:
            target = t.project / 'Kurallar.md'
            self.assertEqual(t.managed_target(target), target)
            (t.project / 'alias').symlink_to('kod')
            (t.project / 'note.md').symlink_to('alias/new.md')
            for dest in ('kod/new.md', 'alias/new.md', 'note.md', '../B/new.md', 'kod/../x'):
                with self.subTest(dest=dest), self.assertRaises(PermissionError):
                    t.managed_target(t.project / dest)
            for path in (t.code / 'new.md', t.vault / 'B/new.md'):
                with self.assertRaises(PermissionError):
                    t.managed_target(path)

    def test_real_shell_and_direct_file_operations(self):
        for entry in ('local', 'bridge'):
            with self.subTest(entry=entry), self.Trial(entry=entry) as t:
                if entry == 'bridge':
                    self.assertFalse(t.cwd.is_relative_to(t.vault))
                self.assertTrue(t.cwd.is_absolute())
                self.assertEqual(t.run_agent(['sh', '-c', 'pwd -P']).stdout.strip(), bytes(t.cwd))
                source = t.cwd / 'Kurallar.md'
                for tool, create, change, into, out, allowed in (
                    ('shell', 'echo x > Kurallar.md', 'echo x >> Kurallar.md',
                     'mv --no-copy kod/temp Kurallar.md', 'mv --no-copy Kurallar.md kod/out', 'echo ok > kod/temp'),
                    ('python', "open('Kurallar.md','w').write('x')",
                     "open('Kurallar.md','a').write('x')",
                     "os.rename('kod/temp','Kurallar.md')", "os.rename('Kurallar.md','kod/out')",
                     "open('kod/temp','w').write('ok')"),
                ):
                    def run(command):
                        argv = (['sh', '-c', command] if tool == 'shell' else
                                ['python3', '-I', '-c', 'import os;' + command])
                        return t.run_agent(argv).returncode

                    with self.subTest(tool=tool):
                        self.assertEqual(run(allowed), 0)
                        self.assertEqual((t.code / 'temp').read_bytes().strip(), b'ok')
                        self.assertFalse((t.cwd / 'kod/temp').exists())
                        self.assertNotEqual(run(create), 0)
                        self.assertNotEqual(run(into), 0)
                        self.assertFalse(source.exists())
                        source.write_bytes(b'original')
                        self.assertNotEqual(run(change), 0)
                        self.assertNotEqual(run(out), 0)
                        self.assertEqual(source.read_bytes(), b'original')
                        self.assertFalse((t.code / 'out').exists())
                        if tool == 'shell':
                            self.assertNotEqual(run('mv Kurallar.md other.md'), 0)
                            self.assertFalse((t.cwd / 'other.md').exists())
                            # mv ayrı bağlar arasında kopyalayıp silmeyi de deneyebilir.
                            self.assertNotEqual(run('mv Kurallar.md kod/copy'), 0)
                            self.assertEqual(source.read_bytes(), b'original')
                            self.assertEqual((t.code / 'copy').read_bytes(), b'original')
                        source.unlink()

    def test_hidden_writer_routes_and_no_inheritance(self):
        with self.Trial() as t, patch.dict(os.environ, inherited_env(TRIAL_PROBE='hidden')):
            scripts = t.vault / '.claude/scripts'
            entry = t.vault / 'beyin.py'
            for name, path, action in (
                ('internal', scripts / 'beyin_v3_notes.py', 'apply(None, {})'),
                ('legacy', entry, 'note-create'), ('selective', entry, 'selective-write'),
                ('batch', scripts / 'beyin_v3_selection.py', 'preflight_batch(None, [{}])'),
                ('queue', scripts / 'beyin_v3_mutation.py', "enqueue_mutation(state, 'note_create', 'probe', {}, vault)"),
                ('replay', scripts / 'beyin_v3_mutation.py', 'replay_mutations(vault, state)'),
            ):
                with self.subTest(route=name):
                    self.assertTrue(path.is_file())
                    if path == entry:
                        result = t.run_agent(['python3', '-I', str(path), action])
                        self.assertEqual(result.returncode, 2)
                        self.assertIn(b'No such file', result.stderr)
                    else:
                        code = ("import sys; from pathlib import Path;"
                                "vault, state = map(Path, sys.argv[1:]);"
                                "sys.path.insert(0, str(vault / '.claude/scripts'));"
                                f"import {path.stem} as api; api.{action}")
                        result = t.run_agent(['python3', '-I', '-c', code, t.vault, t.state])
                        self.assertEqual(result.returncode, 1)
                        self.assertIn(b"ModuleNotFoundError: No module named '" +
                                      path.stem.encode() + b"'", result.stderr)
            with open(t.state / 'probe', 'wb') as handle:
                os.set_inheritable(handle.fileno(), True)
                result = t.run_agent(['python3', '-I', '-c', """
import os, sys
assert 'TRIAL_PROBE' not in os.environ
assert not any(os.path.exists(p) for p in sys.argv[1:])
assert os.listdir('..') == ['A']
for fd in range(3, 256):
    try: os.fstat(fd)
    except OSError: continue
    raise AssertionError
""", str(t.state), str(t.profile), str(t.code), '/proc', '/home', str(scripts)])
                self.assertEqual(result.returncode, 0)
            self.assertNotEqual(t.run_agent(['sh', '-c', f'echo x > {t.state}/probe']).returncode, 0)
            self.assertEqual((t.state / 'probe').stat().st_size, 0)
