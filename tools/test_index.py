#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Phosphor Works Team
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of tools/index.py, with local Git repositories and archives: no network."""

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('index', HERE / 'index.py')
INDEX = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INDEX)


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
    return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org', '-c',
                           'init.defaultBranch=main', *args], cwd=cwd, env=env, check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()


class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, name, version, manifest_extra=None, files=None, executable=()):
        """A package repository tagged v<version>. Returns (source, commit, tree)."""
        repo = self.root / 'repos' / name
        if not (repo / '.git').exists():
            repo.mkdir(parents=True)
            git(repo, 'init', '-q')
        manifest = {'id': name, 'version': version, 'api_version': 1, 'entry': 'main',
                    'modules': {'main': 'init.luau'}, **(manifest_extra or {})}
        (repo / 'package.json').write_text(json.dumps(manifest))
        (repo / 'init.luau').write_text(f'return {{ version = "{version}" }}\n')
        (repo / '.github').mkdir(exist_ok=True)
        (repo / '.github' / 'ci.yml').write_text('on: push\n')
        for path, data in (files or {}).items():
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            os.chmod(target, 0o755 if path in executable else 0o644)
        git(repo, 'add', '-A')
        git(repo, 'commit', '-q', '-m', version)
        git(repo, 'tag', 'v' + version)
        commit = git(repo, 'rev-parse', 'HEAD')
        # The tree as the installer keeps it: no dot paths.
        lines = []
        for path in sorted((p for p in repo.rglob('*') if p.is_file() and '.git' not in p.parts
                            and not any(part.startswith('.') for part in p.relative_to(repo).parts)),
                           key=lambda p: str(p.relative_to(repo)).encode()):
            data = path.read_bytes()
            lines.append(f'{hashlib.sha256(data).hexdigest()} {len(data)} {path.relative_to(repo).as_posix()}\n')
        tree = 'sha256-' + hashlib.sha256(''.join(lines).encode()).hexdigest()
        return f'git+file://{repo}', commit, tree

    def entry(self, source, versions, kind='package'):
        return {'source': source, 'kind': kind, 'name': 'Tool', 'description': 'Does a thing.', 'license': 'MIT',
                'homepage': 'https://example.org/tool', 'versions': versions}

    def check(self, entries, base=None, verify_all=True):
        return INDEX.check(entries, base, verify_all, allow_local=True)

    def test_a_good_entry_passes_and_builds(self):
        source, commit, tree = self.repo('tool', '1.0.0')
        entries = {'tool': self.entry(source, {'1.0.0': {'commit': commit, 'tree': tree, 'permissions': []}})}
        self.assertEqual(self.check(entries), [])
        index = INDEX.build_index(entries)
        self.assertEqual(index['indexVersion'], 1)
        self.assertEqual(index['packages']['tool']['versions']['1.0.0']['tree'], tree)
        self.assertTrue(INDEX.render(index).endswith('\n'))

    def test_pins_that_do_not_match_fail(self):
        source, commit, tree = self.repo('tool', '1.0.0')
        cases = {
            'hash to': {'commit': commit, 'tree': 'sha256-' + '0' * 64, 'permissions': []},
            'points to': {'commit': '0' * 40, 'tree': tree, 'permissions': []},
            'declares the permissions': {'commit': commit, 'tree': tree, 'permissions': ['process']},
        }
        for why, pin in cases.items():
            with self.subTest(why=why):
                problems = self.check({'tool': self.entry(source, {'1.0.0': pin})})
                self.assertTrue(any(why in p for p in problems), problems)
        problems = self.check({'tool': self.entry(source, {'2.0.0': {'commit': commit, 'tree': tree,
                                                                     'permissions': []}})})
        self.assertTrue(any('no tag v2.0.0' in p for p in problems), problems)
        problems = self.check({'tool': self.entry(source, {'1.0.0': {'commit': commit, 'tree': tree,
                                                                     'permissions': []}}, kind='library')})
        self.assertTrue(any('has the kind package' in p for p in problems), problems)
        problems = self.check({'other': self.entry(source, {'1.0.0': {'commit': commit, 'tree': tree,
                                                                      'permissions': []}})})
        self.assertTrue(any('has the id tool' in p for p in problems), problems)

    def test_a_short_dependency_names_a_library_of_the_index(self):
        lib_source, lib_commit, lib_tree = self.repo('fmt', '0.3.0', {'kind': 'library'})
        source, commit, tree = self.repo('tool', '1.0.0', {'dependencies': {'fmt': '^0.3'}})
        tool = self.entry(source, {'1.0.0': {'commit': commit, 'tree': tree, 'permissions': []}})
        fmt = self.entry(lib_source, {'0.3.0': {'commit': lib_commit, 'tree': lib_tree, 'permissions': []}},
                         kind='library')
        self.assertEqual(self.check({'tool': tool, 'fmt': fmt}), [])
        problems = self.check({'tool': tool})
        self.assertTrue(any('tool 1.0.0: the dependency fmt is not a library of this index' in p
                            for p in problems), problems)
        other_source, other_commit, other_tree = self.repo('fmt2', '0.3.0')
        problems = self.check({'tool': tool, 'fmt': self.entry(
            other_source, {'0.3.0': {'commit': other_commit, 'tree': other_tree, 'permissions': []}})})
        self.assertTrue(any('the dependency fmt is not a library of this index' in p for p in problems), problems)

    def test_the_permissions_of_the_manifest_match(self):
        source, commit, tree = self.repo('tool', '1.0.0', {'permissions': {'process': 'Runs git.',
                                                                          'files.read': 'Reads a file.'}})
        pin = {'commit': commit, 'tree': tree, 'permissions': ['files.read', 'process']}
        self.assertEqual(self.check({'tool': self.entry(source, {'1.0.0': pin})}), [])

    def test_what_the_installer_refuses_fails(self):
        cases = [
            ({'run.luau': b'return {}'}, ('run.luau',), 'executable'),
            ({'lib.so': b'x'}, (), 'code of a kind'),
            ({'blob.dat': b'\x7fELF\x02'}, (), 'binary'),
        ]
        for files, executable, why in cases:
            with self.subTest(why=why):
                name = 'bad' + str(len(why))
                source, commit, tree = self.repo(name, '1.0.0', files=files, executable=executable)
                entry = self.entry(source, {'1.0.0': {'commit': commit, 'tree': tree, 'permissions': []}})
                problems = self.check({name: entry})
                self.assertTrue(any(why in p for p in problems), problems)

    def test_entries_are_checked_without_a_fetch(self):
        good = {'1.0.0': {'commit': 'a' * 40, 'tree': 'sha256-' + 'b' * 64, 'permissions': []}}
        cases = [
            ('-bad', self.entry('gh:a/b', good), 'package ID'),
            ('tool', {**self.entry('gh:a/b', good), 'extra': 1}, 'unknown fields'),
            ('tool', self.entry('http://example.org/a.tar.gz', good), 'plain HTTP'),
            ('tool', self.entry('git+file:///srv/tool', good), None),
            ('tool', {**self.entry('gh:a/b', good), 'kind': 'app'}, 'kind must'),
            ('tool', {**self.entry('gh:a/b', good), 'name': ''}, 'name must'),
            ('tool', {**self.entry('gh:a/b', good), 'license': 'not a license!'}, 'license must'),
            ('tool', {**self.entry('gh:a/b', good), 'homepage': 'http://x'}, 'homepage must'),
            ('tool', self.entry('gh:a/b', {}), 'versions must'),
            ('tool', self.entry('gh:a/b', {'1.0': good['1.0.0']}), 'X.Y.Z'),
            ('tool', self.entry('gh:a/b', {'1.0.0': {**good['1.0.0'], 'commit': 'xyz'}}), 'commit of 40'),
            ('tool', self.entry('gh:a/b', {'1.0.0': {**good['1.0.0'], 'tree': 'sha256-1'}}), 'tree must'),
            ('tool', self.entry('gh:a/b', {'1.0.0': {**good['1.0.0'], 'permissions': ['root']}}), 'permissions must'),
            ('tool', self.entry('gh:a/b', {'1.0.0': {**good['1.0.0'], 'permissions': ['process', 'files.read']}}),
             'permissions must'),
            ('tool', self.entry('https://example.org/a.tar.gz', good), 'archiveSha256'),
        ]
        for package_id, entry, why in cases:
            with self.subTest(why=why or 'local'):
                problems = INDEX.check_entry(package_id, entry, allow_local=False)
                if why is None:
                    self.assertTrue(any('local file' in p for p in problems), problems)
                else:
                    self.assertTrue(any(why in p for p in problems), problems)

    def test_one_source_for_each_id(self):
        pin = {'1.0.0': {'commit': 'a' * 40, 'tree': 'sha256-' + 'b' * 64, 'permissions': []}}
        problems = INDEX.check({'one': self.entry('gh:alice/fmt', pin), 'two': self.entry('gh:Alice/FMT', pin)},
                               None, False, False)
        self.assertTrue(any('names the same source' in p for p in problems), problems)

    def test_a_reviewed_pin_never_changes(self):
        work = self.root / 'index'
        work.mkdir()
        git(work, 'init', '-q')
        (work / 'packages').mkdir()
        pin = {'commit': 'a' * 40, 'tree': 'sha256-' + 'b' * 64, 'permissions': []}
        (work / 'packages' / 'tool.json').write_text(json.dumps(self.entry('gh:a/tool', {'1.0.0': pin})))
        git(work, 'add', '-A')
        git(work, 'commit', '-q', '-m', 'base')
        old_root = INDEX.ROOT
        INDEX.ROOT = work
        try:
            changed = {'tool': self.entry('gh:a/tool', {'1.0.0': {**pin, 'tree': 'sha256-' + 'c' * 64}})}
            problems = INDEX.check(changed, 'HEAD', False, False)
            self.assertTrue(any('never changes' in p for p in problems), problems)
            moved = {'tool': self.entry('gh:b/tool', {'1.0.0': pin})}
            problems = INDEX.check(moved, 'HEAD', False, False)
            self.assertTrue(any('source changed' in p for p in problems), problems)
            # A removal delists the package, and an unchanged version is not fetched again.
            self.assertEqual(INDEX.check({}, 'HEAD', False, False), [])
            self.assertEqual(INDEX.check({'tool': self.entry('gh:a/tool', {'1.0.0': pin})}, 'HEAD', False, False), [])
        finally:
            INDEX.ROOT = old_root

    def test_an_archive_source(self):
        manifest = {'id': 'pack', 'version': '2.0.0', 'api_version': 1, 'entry': 'main', 'modules': {'main': 'init.luau'}}
        files = {'pack-2.0.0/package.json': json.dumps(manifest).encode(), 'pack-2.0.0/init.luau': b'return {}\n',
                 'pack-2.0.0/.hidden': b'x'}
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            for path, data in files.items():
                info = tarfile.TarInfo(path)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        path = self.root / 'pack.tar.gz'
        path.write_bytes(buffer.getvalue())
        sha = hashlib.sha256(buffer.getvalue()).hexdigest()
        lines = ''.join(f'{hashlib.sha256(d).hexdigest()} {len(d)} {p}\n' for p, d in
                        sorted([('init.luau', b'return {}\n'), ('package.json', json.dumps(manifest).encode())]))
        tree = 'sha256-' + hashlib.sha256(lines.encode()).hexdigest()
        entry = self.entry(f'file://{path}', {'2.0.0': {'archiveSha256': sha, 'tree': tree, 'permissions': []}})
        self.assertEqual(self.check({'pack': entry}), [])
        entry['versions']['2.0.0']['archiveSha256'] = '0' * 64
        self.assertTrue(any('SHA-256' in p for p in self.check({'pack': entry})))

    def test_the_index_file_is_checked(self):
        work = self.root / 'repo'
        shutil.copytree(HERE.parent, work, ignore=shutil.ignore_patterns('.git', '__pycache__'))
        tool = work / 'tools' / 'index.py'
        run = lambda *args: subprocess.run([sys.executable, '-I', str(tool), *args], capture_output=True, text=True,
                                           timeout=60)
        self.assertEqual(run('build').returncode, 0)
        self.assertEqual(run('build', '--check').returncode, 0)
        pin = {'commit': 'a' * 40, 'tree': 'sha256-' + 'b' * 64, 'permissions': []}
        (work / 'packages').mkdir(exist_ok=True)
        (work / 'packages' / 'tool.json').write_text(json.dumps(self.entry('gh:a/tool', {'1.0.0': pin})))
        result = run('build', '--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('not up to date', result.stderr)
        self.assertEqual(run('build').returncode, 0)
        self.assertEqual(run('build', '--check').returncode, 0)
        index = json.loads((work / 'index.json').read_text())
        self.assertEqual(list(index['packages']), ['tool'])


if __name__ == '__main__':
    unittest.main()
