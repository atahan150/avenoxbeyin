"""Disposable homes and a fixed clock for the selective recording tests."""
from datetime import datetime, timezone
import importlib
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from v3_package_helpers import ROOT, clean_environ, inherited_env, isolated_env


class SelectionCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.enterContext(clean_environ())
        self.enterContext(patch.dict(os.environ, isolated_env(self.root / 'home'), clear=True))
        self.env = inherited_env()
        self.now = datetime(2026, 12, 14, 10, tzinfo=timezone.utc)
        runtime = ROOT / 'template/.claude/scripts'
        name = 'beyin_v3_selection_state'
        if not (runtime / (name + '.py')).is_file():
            self.fail('Selective state interface is missing')
        self.enterContext(patch.object(sys, 'path', [str(runtime), *sys.path]))
        self.selection = importlib.import_module(name)
        for member in ('Context', 'inspect_state', 'set_mode'):
            if not callable(getattr(self.selection, member, None)):
                self.fail('Missing selective state interface: ' + member)
        self.ctx = self.context('fixture')
        self.vault, self.state = self.ctx.vault, self.ctx.state

    def context(self, name):
        base = self.root / name
        vault, state = base / 'vault', base / 'state'
        vault.mkdir(parents=True)
        state.mkdir(mode=0o700)
        return self.selection.Context(vault, state, lambda: self.now)


def tree_bytes(root):
    """Include empty directories so a refused operation cannot hide setup work."""
    return {path.relative_to(root).as_posix(): None if path.is_dir() else path.read_bytes()
            for path in root.rglob('*')}


def content_rows(store):
    with store._connect() as db:
        return tuple(tuple(db.execute(f'SELECT * FROM {table} ORDER BY 1'))
                     for table in ('records', 'events', 'receipts'))


def side_effects(before, after, old_rows, new_rows, copies, temps, remote_calls):
    paths = {path for path in before.keys() | after.keys() if before.get(path, ...) != after.get(path, ...)}
    inbox = sum('inbox' in path.casefold() or 'yakala' in path.casefold() for path in paths)
    db_rows = sum(len(set(new) - set(old)) + len(set(old) - set(new))
                  for old, new in zip(old_rows, new_rows))
    return len(paths) - inbox, db_rows, inbox, copies, temps, remote_calls
