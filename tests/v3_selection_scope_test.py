"""Selective project authorization over disposable directories."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import importlib
import io
import json
import os
from pathlib import Path
import sys
from threading import Barrier
from types import SimpleNamespace
import unicodedata
from unittest.mock import patch

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase


class SelectionScopeTest(SelectionCase):
    def scope_module(self):
        name = 'beyin_v3_selection_scope'
        if not (ROOT / 'template/.claude/scripts' / (name + '.py')).is_file():
            self.fail('Selective scope interface is missing')
        scope = importlib.import_module(name)
        for member in ('resolve', 'change_binding', 'inspect_bindings'):
            if not callable(getattr(scope, member, None)):
                self.fail('Missing selective scope interface: ' + member)
        return scope

    def open_selection(self):
        view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), 'on')
        self.assertEqual(view['mode'], 'on')

    def directory(self, name, *, git=None):
        d = self.root / name
        d.mkdir(parents=True)
        if git == 'directory':
            (d / '.git').mkdir()
        elif git == 'file':
            (d / '.git').write_text('gitdir: ../synthetic-metadata\n', encoding='utf-8')
        return d

    def map_projects(self, folders):
        self.scope_file.write_text(json.dumps({'folders': folders}, ensure_ascii=False), encoding='utf-8')

    @property
    def scope_file(self):
        return self.vault / '.beyin-projects.json'

    def bind(self, scope, root, folder):
        return scope.change_binding(self.ctx, scope.inspect_bindings(self.ctx), 'bind',
                                    {'root': str(root), 'folder': folder})

    def target(self, scope, root, cwd=None):
        return scope.resolve(self.ctx, (root,), cwd if cwd is not None else root)

    def test_real_project(self):
        self.open_selection()
        a = self.directory('outside-a/İzmir', git='directory')
        b = self.directory('outside-b/İzmir', git='file')
        c = self.directory('outside-c/İzmir', git='directory')
        child = self.directory('outside-a/İzmir/src/lib')
        neighbor = self.directory('outside-a/İzmir-extra')
        first = self.directory('fixture/vault/Notlar/İzmir')
        second = self.directory('fixture/vault/Arşiv/İzmir')
        self.map_projects({'Notlar/İzmir': 'İzmir', 'Arşiv/İzmir': 'İzmir'})
        scope = self.scope_module()
        self.assertIsNone(self.target(scope, a))
        for root, folder in ((a, 'Notlar/İzmir'), (b, 'Arşiv/İzmir'), (c, 'Notlar/İzmir')):
            self.assertEqual(self.bind(scope, root, folder)['mode'], 'on')
        resolved_a, resolved_b, resolved_c = (self.target(scope, root) for root in (a, b, c))
        self.assertEqual(resolved_a['folder'], 'Notlar/İzmir')
        self.assertIsNone(self.target(scope, Path('İzmir'), child))
        self.assertIsNone(scope.resolve(self.ctx, (), child))
        self.assertEqual(resolved_a['project'], 'İzmir')
        a_id, b_id = resolved_a['project_id'], resolved_b['project_id']
        child_id = self.target(scope, a, child)['project_id']
        self.assertNotEqual(a_id, b_id)
        self.assertEqual(child_id, a_id)
        self.assertEqual(resolved_c['project_id'], a_id)
        self.assertEqual(self.target(scope, first)['project_id'], a_id)
        self.assertEqual(self.target(scope, second)['project_id'], b_id)
        self.assertNotEqual(resolved_a['binding'], resolved_c['binding'])
        self.assertIsNone(self.target(scope, neighbor))
        self.assertIsNone(scope.resolve(self.ctx, (a, c), a))
        if not (a.parent / 'izmir').exists():
            self.assertIsNone(self.target(scope, a.parent / 'izmir'))
        nfd = unicodedata.normalize('NFD', first.name)
        if not (first.parent / nfd).exists():
            self.assertIsNone(self.target(scope, first.parent / nfd))
            distinct = self.directory('fixture/vault/Notlar/' + nfd)
            self.map_projects({'Notlar/İzmir': 'first', 'Notlar/' + nfd: 'second'})
            self.assertEqual(self.target(scope, distinct)['project'], 'second')
            self.assertEqual(self.target(scope, first)['project'], 'first')

    def test_replaced_directory(self):
        self.open_selection()
        base = self.directory('outside/base', git='directory')
        nested = self.directory('outside/base/bound')
        child = self.directory('outside/base/child')
        submodule = self.directory('outside/base/submodule', git='file')
        clone = self.directory('outside/base/clone', git='directory')
        worktree = self.directory('copy/base', git='file')
        away = self.directory('unrelated')
        first = self.directory('fixture/vault/Projects/A')
        self.directory('fixture/vault/Projects/A/Inner', git='file')
        self.directory('fixture/vault/Projects/B')
        self.map_projects({'Projects/A': 'A', 'Projects/B': 'B'})
        scope = self.scope_module()
        self.assertEqual(self.bind(scope, base, 'Projects/A')['mode'], 'on')
        self.assertEqual(self.bind(scope, nested, 'Projects/B')['mode'], 'on')
        self.assertIsNotNone(self.target(scope, base, child))
        self.assertIsNotNone(self.target(scope, nested))
        nested.rename(self.root / 'moved-nested')
        self.assertIsNone(self.target(scope, nested))
        nested.mkdir()
        self.assertIsNone(self.target(scope, base, nested))
        for bad in (submodule, clone, worktree, away, base / '..' / 'base', first / 'Inner'):
            with self.subTest(path=bad.name):
                self.assertIsNone(self.target(scope, base, bad))
        self.assertIsNone(self.target(scope, first, first / 'Inner'))
        self.assertIsNone(self.target(scope, worktree))
        self.assertIsNone(scope.resolve(self.ctx, (base, worktree), base))
        self.assertEqual(self.bind(scope, submodule, 'Projects/B')['mode'], 'on')
        self.assertIsNotNone(self.target(scope, submodule))
        self.assertIsNone(self.target(scope, base, submodule))
        alias = base / 'alias'
        if os.name != 'nt':
            alias.symlink_to(away, target_is_directory=True)
            self.assertIsNone(self.target(scope, base, alias))
        original = Path.lstat

        def windows_redirect(path):
            info = original(path)
            if path == child:
                return SimpleNamespace(st_mode=info.st_mode, st_ino=info.st_ino,
                                       st_dev=info.st_dev, st_reparse_tag=0xA0000003)
            return info
        with patch.object(Path, 'lstat', windows_redirect):
            self.assertIsNone(self.target(scope, base, child))
        old = self.target(scope, first)
        first.rename(self.root / 'moved-target')
        self.assertIsNone(self.target(scope, base))
        first.mkdir()
        self.assertIsNone(self.target(scope, base))
        self.assertNotEqual(self.target(scope, first)['binding'], old['binding'])
        base.rename(self.root / 'moved-root')
        base.mkdir()
        self.assertIsNone(self.target(scope, base))

    def test_rebind(self):
        self.open_selection()
        a = self.directory('outside-a/repo')
        b = self.directory('outside-b/repo')
        self.directory('fixture/vault/A')
        self.directory('fixture/vault/B')
        scope = self.scope_module()
        one = self.bind(scope, a, 'A')
        two = self.bind(scope, b, 'B')
        self.assertEqual(one['bindings_generation'] + 1, two['bindings_generation'])
        old_binding = self.target(scope, a)['binding']
        other_binding = self.target(scope, b)['binding']
        self.assertEqual(self.bind(scope, a, 'B')['code'], 409)
        self.assertEqual(scope.change_binding(self.ctx, one, 'unbind', old_binding)['code'], 409)
        removed = scope.change_binding(self.ctx, two, 'unbind', old_binding)
        self.assertIsNone(self.target(scope, a))
        self.assertEqual(removed['bindings_generation'], two['bindings_generation'] + 1)
        new = self.bind(scope, a, 'A')
        new_binding = self.target(scope, a)['binding']
        self.assertNotEqual(new_binding, old_binding)
        self.assertEqual(new_binding['generation'], new['bindings_generation'])
        self.assertEqual(self.target(scope, b)['binding'], other_binding)
        bindings = self.state / 'selective/bindings.json'
        if os.name == 'posix':
            self.assertEqual(bindings.stat().st_mode & 0o077, 0)

    def test_strict_scope_read(self):
        self.open_selection()
        top = self.directory('fixture/vault/Projects')
        child = self.directory('fixture/vault/Projects/Child')
        upper = self.directory('fixture/vault/Projects/Sample')
        lower = top / 'sample'
        case_sensitive = not lower.exists()
        if case_sensitive:
            lower.mkdir()
        # The default reader has historically accepted the last exact key.
        projects = importlib.import_module('beyin_v3_projects')
        self.scope_file.write_text('{"folders":{"Projects":"A","Projects":"B"}}', encoding='utf-8')
        self.assertEqual(projects.read_project_scopes(self.vault)['folders'], [('projects', 'B')])
        refused = (
            '{"folders":{"Projects":"A"},"folders":{"Projects":"B"}}',
            '{"shared_unscoped":true,"shared_unscoped":false,"folders":{"Projects":"A"}}',
            '{"folders":{"Projects":"A","Projects":"B"}}',
            '{"folders":{"Projects":"A","Projects/":"B"}}',
            '{"folders":{"Projects":"A","Projects/Child":{"a":1,"a":2}}}',
        )
        scope = self.scope_module()
        stderr, stdout = io.StringIO(), io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(stdout):
            for data in refused:
                self.scope_file.write_text(data, encoding='utf-8')
                with self.subTest(data=data):
                    self.assertIsNone(self.target(scope, top))
            self.map_projects({'Projects': 'A', 'Projects/Child': ''})
            self.assertIsNone(self.target(scope, child))
            self.assertEqual(self.target(scope, top)['project'], 'A')
            self.map_projects({'Projects': 'A', 'Projects/./Child': 'B'})
            self.assertIsNone(self.target(scope, child))
            self.map_projects({'Projects': 'A', 'Projects/Child': 'B'})
            real_component = projects._real_component

            def lost_component(parent, name):
                if parent == top and name == child.name:
                    raise FileNotFoundError
                return real_component(parent, name)

            def read_with_lost_child(*args, **kwargs):
                with patch.object(projects, '_real_component', side_effect=lost_component):
                    return projects.read_project_scopes(*args, **kwargs)

            with patch.object(scope, 'read_project_scopes', side_effect=read_with_lost_child):
                self.assertIsNone(self.target(scope, child))
                self.assertEqual(self.target(scope, top)['project'], 'A')
            self.assertEqual(self.target(scope, child)['project'], 'B')
            self.map_projects({'Projects/Sample': 'Upper', 'Projects/sample': 'Lower'})
            if case_sensitive:
                self.assertEqual(self.target(scope, upper)['project'], 'Upper')
                self.assertEqual(self.target(scope, lower)['project'], 'Lower')
                self.assertNotEqual(self.target(scope, upper)['project_id'], self.target(scope, lower)['project_id'])
            else:
                self.assertIsNone(self.target(scope, upper))
        self.assertEqual(stderr.getvalue(), '')
        self.assertEqual(stdout.getvalue(), '')

    def test_kapi_permission_is_only_evidence(self):
        self.open_selection()
        root = self.directory('external/ReadOnly', git='directory')
        self.directory('fixture/vault/Project')
        scope = self.scope_module()
        grant = {'id': 'prj_' + 'a' * 24, 'root': str(root), 'project': 'Other display name',
                 'fs_id': scope.kapi.fs_id(root), 'summary': True}
        registry = self.state / scope.kapi.REGISTRY

        def write_grant(*links):
            registry.write_text(json.dumps({'schema': 1, 'vault': str(self.vault), 'links': links}),
                                encoding='utf-8')

        write_grant(grant)
        self.assertIsNone(self.target(scope, root))
        self.assertEqual(self.bind(scope, root, 'Project')['mode'], 'on')
        target = self.target(scope, root)
        self.assertEqual(target['project'], 'Project')
        write_grant(dict(grant, project='Updated name'))
        self.assertEqual(self.target(scope, root), target)
        write_grant()
        self.assertIsNone(self.target(scope, root))
        write_grant(dict(grant, id='prj_' + 'b' * 24))
        self.assertIsNone(self.target(scope, root))
        write_grant(dict(grant, fs_id=[grant['fs_id'][0], grant['fs_id'][1] + 1]))
        self.assertIsNone(self.target(scope, root))
        write_grant(grant, dict(grant, id='prj_' + 'c' * 24))
        self.assertIsNone(self.target(scope, root))

    def test_binding_table_and_scope_files_fail_closed(self):
        self.open_selection()
        root = self.directory('external/Project')
        target = self.directory('fixture/vault/Project')
        scope = self.scope_module()
        self.assertEqual(self.bind(scope, root, 'Project')['mode'], 'on')
        table = self.state / 'selective/bindings.json'
        original = table.read_bytes()
        for damaged in (b'{"schema":1,"schema":1}', original.replace(b'"vault_id":"', b'"vault_id":"a')):
            table.write_bytes(damaged)
            self.assertIsNone(self.target(scope, root))
            self.assertEqual(self.bind(scope, root, 'Project')['code'], 503)
            self.assertEqual(table.read_bytes(), damaged)
        table.write_bytes(original)
        self.assertIsNotNone(self.target(scope, root))
        if os.name == 'posix':
            table.chmod(0o644)
            self.assertIsNone(self.target(scope, root))
            table.chmod(0o600)
            alias_target = self.state / 'table-copy'
            table.rename(alias_target)
            table.symlink_to(alias_target)
            self.assertIsNone(self.target(scope, root))
            os.mkfifo(self.scope_file)
            self.assertIsNone(self.target(scope, target))
            self.scope_file.unlink()
        self.scope_file.write_bytes(b' ' * (1024 * 1024 + 1))
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertIsNone(self.target(scope, target))
        self.assertEqual(stderr.getvalue(), '')

    def test_invalid_binding_targets_are_bad_requests(self):
        self.open_selection()
        root = self.directory('external/Project')
        project = self.directory('fixture/vault/Project')
        outside_file = root / 'regular.txt'
        inside_file = self.vault / 'regular.txt'
        for path in (outside_file, inside_file):
            path.touch()

        scope = self.scope_module()
        initial = scope.inspect_bindings(self.ctx)
        cases = [(root / 'Missing', project.name), (outside_file, project.name),
                 (root, 'Missing'), (root, inside_file.name), (root, inside_file.name + '/child'),
                 (project, project.name), (self.vault.parent, project.name)]
        if os.name == 'posix':
            alias = self.vault / 'Linked'
            alias.symlink_to(root, target_is_directory=True)
            cases.append((root, alias.name))

        for external, folder in cases:
            with self.subTest(root=external.name, folder=folder):
                self.assertEqual(self.bind(scope, external, folder),
                                 {'code': 400, 'reason': 'invalid_request'})
        self.assertEqual(scope.inspect_bindings(self.ctx), initial)

    def test_binding_io_errors_are_unavailable(self):
        self.open_selection()
        root = self.directory('external/Project')
        project = self.directory('fixture/vault/Project')
        scope = self.scope_module()
        initial = scope.inspect_bindings(self.ctx)
        fields = {'root': str(root), 'folder': project.name}
        unavailable = {'code': 503, 'reason': 'config_error'}

        def change():
            return scope.change_binding(self.ctx, initial, 'bind', fields)

        for operation, error in (('_kapi_links', FileNotFoundError), ('_kapi_links', ValueError),
                                 ('_publish', FileNotFoundError)):
            with self.subTest(operation=operation, error=error.__name__):
                with patch.object(scope, operation, side_effect=error):
                    self.assertEqual(change(), unavailable)
        canonical_directory = scope.canonical_directory

        def unreadable_target(path):
            if path == project:
                raise PermissionError
            return canonical_directory(path)

        with patch.object(scope, 'canonical_directory', side_effect=unreadable_target):
            self.assertEqual(change(), unavailable)
        with patch.object(scope.kapi, 'linked_root', return_value=None):
            self.assertEqual(change(), unavailable)
        self.assertEqual(scope.inspect_bindings(self.ctx), initial)
        (self.state / 'selective/bindings.json').write_bytes(b'broken table')
        self.assertEqual(change(), unavailable)

    def test_binding_target_lost_before_publish_conflicts(self):
        self.open_selection()
        root = self.directory('external/Project')
        project = self.directory('fixture/vault/Project')
        scope = self.scope_module()
        initial = scope.inspect_bindings(self.ctx)
        read_links = scope._kapi_links

        def read_links_after_target_moves(*args):
            project.rename(project.with_name('Moved'))
            return read_links(*args)

        with patch.object(scope, '_kapi_links', side_effect=read_links_after_target_moves):
            self.assertEqual(self.bind(scope, root, project.name), {'code': 409, 'reason': 'conflict'})
        self.assertEqual(scope.inspect_bindings(self.ctx), initial)

    def test_two_bind_changes_serialize_and_failed_publish_preserves_table(self):
        self.open_selection()
        first = self.directory('external/First')
        second = self.directory('external/Second')
        self.directory('fixture/vault/Project')
        scope = self.scope_module()
        snapshot = scope.inspect_bindings(self.ctx)
        start = Barrier(2, timeout=5)

        def attempt(root):
            start.wait()
            return scope.change_binding(self.ctx, snapshot, 'bind',
                                        {'root': str(root), 'folder': 'Project'})

        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = [executor.submit(attempt, root) for root in (first, second)]
            results = [future.result(timeout=10) for future in pending]
        self.assertEqual(sorted(result.get('code', 200) for result in results), [200, 409])
        current = scope.inspect_bindings(self.ctx)
        self.assertEqual(current['bindings_generation'], 1)
        self.assertEqual(len(current['bindings']), 1)
        winner = Path(current['bindings'][0]['root'])
        other = second if winner == first else first
        self.assertIsNotNone(self.target(scope, winner))
        self.assertIsNone(self.target(scope, other))

        with patch('beyin_v3_selection_state.os.replace', side_effect=OSError):
            self.assertEqual(self.bind(scope, other, 'Project')['code'], 503)
        self.assertEqual(scope.inspect_bindings(self.ctx), current)
        self.assertEqual(list((self.state / 'selective').glob('.selective-*')), [])

    def test_internal_binding_changes_with_mapping(self):
        self.open_selection()
        root = self.directory('fixture/vault/Project')
        self.map_projects({'Project': 'Before'})
        scope = self.scope_module()
        before = self.target(scope, root)
        self.assertEqual(self.target(scope, root), before)
        self.map_projects({'Project': 'After'})
        after = self.target(scope, root)
        self.assertEqual(after['project_id'], before['project_id'])
        self.assertNotEqual(after['binding'], before['binding'])
        self.map_projects({'Project': 'Before'})
        restored = self.target(scope, root)
        self.assertNotEqual(restored['binding'], before['binding'])

    def test_installed_resolution_matches_source(self):
        self.open_selection()
        root = self.directory('external/Project')
        self.directory('fixture/vault/Project')
        scope = self.scope_module()
        setup = install(self.vault, self.state, self.env)
        self.assertEqual(setup.returncode, 0)
        self.assertEqual(self.bind(scope, root, 'Project')['mode'], 'on')
        runtime = self.vault / '.claude/scripts'
        result = run_python(__file__, ('probe', runtime, self.vault, self.state, root), ROOT, self.env)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, b'')
        self.assertEqual(json.loads(result.stdout), self.target(scope, root))


def probe(runtime, vault, state, root):
    sys.path.insert(0, runtime)
    from beyin_v3_selection_scope import resolve
    from beyin_v3_selection_state import Context

    ctx = Context(Path(vault), Path(state), lambda: datetime.now(timezone.utc))
    folder = Path(root)
    print(json.dumps(resolve(ctx, (folder,), folder)))


if __name__ == '__main__' and len(sys.argv) == 6 and sys.argv[1] == 'probe':
    probe(*sys.argv[2:])
