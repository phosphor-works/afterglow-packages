#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Phosphor Works Team
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build and check the package index of Afterglow.

  python3 -I tools/index.py build [--check]
  python3 -I tools/index.py check [--base REF | --all] [--allow-local]

Each package is one file, packages/<id>.json. `build` writes index.json from
them, and with --check fails when index.json is not up to date. `check`
checks every entry against its rules, and fetches each version that is new
since REF (or every version with --all) the way `afterglow pkg add` fetches
it: the tag must still point to the pinned commit, the files must hash to the
pinned tree, the manifest must match the entry, and the package must hold
only what the installer accepts. A pin that REF has never changes, and two
entries never name one source. --allow-local accepts file: and git+file:
sources, for the tests.

The tree hash and the file rules follow phosphor-packages in phosphor-libs:
src/treehash.cpp (the hash), src/staging.cpp and src/gitfetcher.cpp (which
files a package keeps), src/archivefetcher.cpp (archives) and
src/packageindex.cpp (the index format). tools/check_package.py holds the
manifest and file rules of Afterglow.
"""

import argparse
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ROOT / 'packages'
INDEX = ROOT / 'index.json'
INDEX_VERSION = 1


def load_checker():
    spec = importlib.util.spec_from_file_location('check_package', Path(__file__).resolve().parent / 'check_package.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHECK = load_checker()

HEX = re.compile(r'[0-9a-f]+')
TREE = re.compile(r'sha256-[0-9a-f]{64}')
GH = re.compile(r'gh:([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})')
ARCHIVE_SUFFIXES = ('.tar', '.tar.gz', '.tgz', '.tar.xz', '.tar.zst', '.tar.bz2', '.zip')
ENTRY_FIELDS = {'source', 'kind', 'name', 'description', 'license', 'homepage', 'versions'}
PIN_FIELDS = {'commit', 'archiveSha256', 'tree', 'permissions'}
SPDX = re.compile(r'[A-Za-z0-9.+-]+(?: (?:AND|OR|WITH) [A-Za-z0-9.+-]+)*')
MAX_VERSIONS = 256
MAX_PACKAGES = 10000
DOWNLOAD_LIMIT = 32 * 1024 * 1024
TIMEOUT = 300


class Problem(Exception):
    pass


# Sources, as phosphor-packages reads them (src/source.cpp).

def parse_source(spec):
    """(kind, url) of a source spec, or raise Problem."""
    if not isinstance(spec, str) or not 1 <= len(spec) <= 512 or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in spec):
        raise Problem('the source must be 1 to 512 characters with no spaces or control characters')
    match = GH.fullmatch(spec)
    if spec.startswith('gh:'):
        repo = match.group(2) if match else ''
        if not match or repo in ('.', '..') or repo.endswith('.git'):
            raise Problem('the source must be gh:OWNER/REPOSITORY')
        return 'git', f'https://github.com/{match.group(1).lower()}/{repo.lower()}.git'
    if spec.startswith('git+'):
        url = spec[4:]
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ('https', 'file') or parsed.username or parsed.fragment \
                or (parsed.scheme == 'https' and not parsed.hostname) or (parsed.scheme == 'file' and parsed.netloc):
            raise Problem('the source must be git+https://HOST/PATH or git+file:///PATH')
        return 'git', url
    parsed = urllib.parse.urlsplit(spec)
    if parsed.scheme == 'http':
        raise Problem('the source uses plain HTTP. Use HTTPS')
    if parsed.scheme not in ('https', 'file') or parsed.query or parsed.fragment or parsed.username \
            or not parsed.path.endswith(ARCHIVE_SUFFIXES):
        raise Problem('the source is not gh:OWNER/REPOSITORY, a git+ URL, or an https or file URL of an archive')
    return 'archive', spec


def is_local(url):
    return url.startswith('file:')


# The files that a package keeps, and their tree hash.

class Files:
    """The files of a fetched package, with the checks of Staging."""

    def __init__(self):
        self.files = {}
        self.entries = 0
        self.total = 0

    def count(self):
        self.entries += 1
        if self.entries > CHECK.MAX_ENTRIES:
            raise Problem(f'the source has more than {CHECK.MAX_ENTRIES} entries')

    def add(self, path, data, executable):
        self.count()
        why = CHECK.path_error(path)
        if why:
            raise Problem(why)
        if any(part.startswith('.') for part in path.split('/')):
            return
        if len(self.files) >= CHECK.MAX_FILES:
            raise Problem(f'the package has more than {CHECK.MAX_FILES} files')
        if len(data) > CHECK.MAX_FILE:
            raise Problem(f'{path} is larger than {CHECK.MAX_FILE} bytes')
        if self.total + len(data) > CHECK.MAX_TOTAL:
            raise Problem(f'the package is larger than {CHECK.MAX_TOTAL} bytes')
        why = CHECK.check_file(path, data, executable)
        if why:
            raise Problem(why)
        if path in self.files:
            raise Problem(f'the source holds {path} twice')
        self.files[path] = data
        self.total += len(data)

    def tree(self):
        """The tree hash of src/treehash.cpp."""
        lines = []
        for path in sorted(self.files, key=lambda p: p.encode('utf-8')):
            data = self.files[path]
            lines.append(f'{hashlib.sha256(data).hexdigest()} {len(data)} {path}\n')
        return 'sha256-' + hashlib.sha256(''.join(lines).encode('utf-8')).hexdigest()


def git(*args, input_bytes=None, cwd=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', LC_ALL='C',
               GIT_ASKPASS='/bin/false')
    command = ['git', '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always', '-c',
               'protocol.file.allow=always', '-c', 'core.hooksPath=/dev/null', '-c', 'transfer.fsckObjects=true',
               '-c', 'credential.helper=', *args]
    try:
        result = subprocess.run(command, input=input_bytes, capture_output=True, cwd=cwd, env=env, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Problem(f'git {args[0]} took longer than {TIMEOUT} seconds')
    if result.returncode != 0:
        message = result.stderr.decode('utf-8', 'replace').strip().splitlines()
        raise Problem(f'git {args[0]} failed: {message[-1] if message else ""}')
    return result.stdout


def tags(url):
    """Tag name -> commit, with annotated tags peeled."""
    out = {}
    for line in git('ls-remote', '--tags', url).decode().splitlines():
        sha, _, ref = line.partition('\t')
        if not ref.startswith('refs/tags/'):
            continue
        name = ref[len('refs/tags/'):]
        peeled = name.endswith('^{}')
        name = name.removesuffix('^{}')
        if peeled or name not in out:
            out[name] = sha
    return out


def fetch_git(url, version):
    """(commit, Files) of the tag v<version>."""
    tag = 'v' + version
    with tempfile.TemporaryDirectory() as repo:
        git('init', '--bare', '-q', repo)
        git('-C', repo, 'fetch', '-q', '--no-tags', '--depth', '1', url, f'+refs/tags/{tag}:refs/tags/{tag}')
        commit = git('-C', repo, 'rev-parse', '--verify', '-q', f'refs/tags/{tag}^{{commit}}').decode().strip()
        listing = git('-C', repo, 'ls-tree', '-r', '-z', '-l', '--full-tree', commit)
        files = Files()
        blobs = []
        for record in listing.split(b'\0'):
            if not record:
                continue
            meta, _, path = record.partition(b'\t')
            mode, _, obj, _size = meta.split()
            path = path.decode('utf-8', 'replace')
            if mode not in (b'100644', b'100755'):
                files.count()  # a link or a submodule: never written
                continue
            blobs.append((path, obj.decode(), mode == b'100755'))
        if blobs:
            batch = git('-C', repo, 'cat-file', '--batch', input_bytes=''.join(o + '\n' for _, o, _ in blobs).encode())
            at = 0
            for path, obj, executable in blobs:
                end = batch.index(b'\n', at)
                head = batch[at:end].split()
                if len(head) != 3 or head[0].decode() != obj:
                    raise Problem('git cat-file gave an answer that the check cannot read')
                size = int(head[2])
                files.add(path, batch[end + 1:end + 1 + size], executable)
                at = end + 1 + size + 1
        return commit, files


def download(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == 'file':
        path = Path(urllib.parse.unquote(parsed.path))
        data = path.read_bytes()[:DOWNLOAD_LIMIT + 1]
    else:
        request = urllib.request.Request(url, headers={'User-Agent': 'afterglow-packages index check'})
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            if not response.geturl().startswith('https:'):
                raise Problem(f'the download of {url} left HTTPS')
            data = response.read(DOWNLOAD_LIMIT + 1)
    if len(data) > DOWNLOAD_LIMIT:
        raise Problem(f'the download is larger than {DOWNLOAD_LIMIT} bytes')
    return data


def fetch_archive(url):
    """(sha256, Files, manifest version) of an archive source."""
    data = download(url)
    members = []
    total = 0
    counter = Files()
    if url.endswith('.zip'):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                counter.count()
                path = info.filename
                mode = (info.external_attr >> 16) & 0o170777
                if info.is_dir() or (mode and (mode & 0o170000) not in (0, 0o100000)):
                    continue
                content = archive.read(info)
                total += len(content)
                if total > CHECK.MAX_TOTAL:
                    raise Problem(f'the archive unpacks to more than {CHECK.MAX_TOTAL} bytes')
                members.append((path, content, bool(mode & 0o111)))
    else:
        if url.endswith('.tar.zst'):
            try:
                from compression import zstd  # Python 3.14
            except ImportError:
                raise Problem('this check needs Python 3.14 for a .tar.zst archive')
            data = zstd.decompress(data)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            for info in archive:
                counter.count()
                if not info.isreg() or info.islnk():
                    continue
                content = archive.extractfile(info).read()
                total += len(content)
                if total > CHECK.MAX_TOTAL:
                    raise Problem(f'the archive unpacks to more than {CHECK.MAX_TOTAL} bytes')
                members.append((info.name, content, bool(info.mode & 0o111)))
    cleaned = []
    for path, content, executable in members:
        while path.startswith('./'):
            path = path[2:]
        if path.startswith('/') or '..' in path.split('/'):
            raise Problem(f'the archive member "{path}" leaves the package')
        cleaned.append((path, content, executable))
    firsts = {p.split('/', 1)[0] if '/' in p else '' for p, _, _ in cleaned}
    strip = len(firsts) == 1 and '' not in firsts
    files = Files()
    for path, content, executable in cleaned:
        files.add(path.split('/', 1)[1] if strip else path, content, executable)
    return hashlib.sha256(data).hexdigest(), files


# Entries and the index.

def text(value, limit):
    return isinstance(value, str) and CHECK.one_line(value, limit)


def check_entry(package_id, entry, allow_local):
    """The problems of one entry, without fetching."""
    problems = []
    if not CHECK.ID.fullmatch(package_id) or package_id.startswith('-'):
        return [f'{package_id}: the file name must be a package ID: 1 to 64 letters, digits, _ and -']
    if not isinstance(entry, dict):
        return [f'{package_id}: the entry must be a JSON object']
    unknown = set(entry) - ENTRY_FIELDS
    if unknown:
        problems.append(f'{package_id}: unknown fields {", ".join(sorted(unknown))}')
    try:
        kind, url = parse_source(entry.get('source'))
        if is_local(url) and not allow_local:
            problems.append(f'{package_id}: the source names a local file')
    except Problem as error:
        problems.append(f'{package_id}: {error}')
        kind = None
    if entry.get('kind', 'package') not in ('package', 'library'):
        problems.append(f'{package_id}: kind must be "package" or "library"')
    if not text(entry.get('name'), 64):
        problems.append(f'{package_id}: name must be text of 1 to 64 characters on one line')
    if not text(entry.get('description'), 512):
        problems.append(f'{package_id}: description must be text of 1 to 512 characters on one line')
    if not isinstance(entry.get('license'), str) or not SPDX.fullmatch(entry['license']):
        problems.append(f'{package_id}: license must be an SPDX license expression')
    homepage = entry.get('homepage')
    if not isinstance(homepage, str) or not homepage.startswith('https://') or len(homepage) > 512 \
            or any(ord(c) <= 0x20 for c in homepage):
        problems.append(f'{package_id}: homepage must be an https URL')
    versions = entry.get('versions')
    if not isinstance(versions, dict) or not 1 <= len(versions) <= MAX_VERSIONS:
        problems.append(f'{package_id}: versions must hold 1 to {MAX_VERSIONS} versions')
        return problems
    for version, pin in versions.items():
        where = f'{package_id} {version}'
        if not CHECK.VERSION.fullmatch(version):
            problems.append(f'{where}: a version is X.Y.Z')
            continue
        if not isinstance(pin, dict) or set(pin) - PIN_FIELDS:
            problems.append(f'{where}: a pin holds only commit or archiveSha256, tree and permissions')
            continue
        if kind == 'git':
            commit = pin.get('commit')
            if not isinstance(commit, str) or not HEX.fullmatch(commit) or len(commit) not in (40, 64) \
                    or 'archiveSha256' in pin:
                problems.append(f'{where}: a Git source pins a commit of 40 or 64 hex digits')
        elif kind == 'archive':
            sha = pin.get('archiveSha256')
            if not isinstance(sha, str) or not HEX.fullmatch(sha) or len(sha) != 64 or 'commit' in pin:
                problems.append(f'{where}: an archive source pins an archiveSha256 of 64 hex digits')
        if not isinstance(pin.get('tree'), str) or not TREE.fullmatch(pin['tree']):
            problems.append(f'{where}: tree must be sha256- and 64 hex digits')
        permissions = pin.get('permissions')
        if not isinstance(permissions, list) or any(p not in CHECK.PERMISSIONS for p in permissions) \
                or permissions != sorted(set(permissions)):
            problems.append(f'{where}: permissions must be the sorted names that the manifest declares, of '
                            f'{", ".join(CHECK.PERMISSIONS)}')
    return problems


def read_entries(packages=PACKAGES):
    """id -> entry, from packages/*.json."""
    entries = {}
    if packages.is_dir():
        for path in sorted(packages.glob('*.json')):
            entries[path.stem] = json.loads(path.read_text(encoding='utf-8'))
    return entries


def build_index(entries):
    return {'indexVersion': INDEX_VERSION,
            'packages': {package_id: entries[package_id] for package_id in sorted(entries)}}


def render(index):
    return json.dumps(index, indent=2, ensure_ascii=False, sort_keys=True) + '\n'


def verify_version(package_id, entry, version, entries):
    """Fetches one version as the installer does, and checks it against its pin. ENTRIES is the whole index, which
    resolves a dependency in the short form."""
    where = f'{package_id} {version}'
    pin = entry['versions'][version]
    kind, url = parse_source(entry['source'])
    if kind == 'git':
        tagged = tags(url).get('v' + version)
        if tagged is None:
            raise Problem(f'{where}: {entry["source"]} has no tag v{version}')
        if tagged != pin['commit']:
            raise Problem(f'{where}: the tag v{version} points to {tagged}, and the entry pins {pin["commit"]}')
        commit, files = fetch_git(url, version)
        if commit != pin['commit']:
            raise Problem(f'{where}: the fetch gave the commit {commit}, and the entry pins {pin["commit"]}')
    else:
        sha, files = fetch_archive(url)
        if sha != pin['archiveSha256']:
            raise Problem(f'{where}: the archive has the SHA-256 {sha}, and the entry pins {pin["archiveSha256"]}')
    tree = files.tree()
    if tree != pin['tree']:
        raise Problem(f'{where}: the files hash to {tree}, and the entry pins {pin["tree"]}')
    if 'package.json' not in files.files:
        raise Problem(f'{where}: the package has no package.json')
    with tempfile.TemporaryDirectory() as directory:
        for path, data in files.files.items():
            target = Path(directory) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        problems = []
        CHECK.read_manifest(Path(directory), problems)
        if problems:
            raise Problem(f'{where}: ' + '; '.join(problems))
    manifest = json.loads(files.files['package.json'].decode('utf-8'))
    if manifest.get('id') != package_id:
        raise Problem(f'{where}: the manifest has the id {manifest.get("id")}')
    if manifest.get('version') != version:
        raise Problem(f'{where}: the manifest has the version {manifest.get("version")}')
    if manifest.get('kind', 'package') != entry.get('kind', 'package'):
        raise Problem(f'{where}: the manifest has the kind {manifest.get("kind", "package")}')
    declared = sorted((manifest.get('permissions') or {}).keys())
    if declared != pin['permissions']:
        raise Problem(f'{where}: the manifest declares the permissions {declared}, and the entry has '
                      f'{pin["permissions"]}')
    for dep, value in (manifest.get('dependencies') or {}).items():
        # The short form resolves through this index only, to a library.
        if isinstance(value, str) and entries.get(dep, {}).get('kind', 'package') != 'library':
            raise Problem(f'{where}: the dependency {dep} is not a library of this index. Add the library to the '
                          'index, or name its source in the manifest')


def base_entries(base):
    """id -> entry at the git ref BASE."""
    try:
        names = subprocess.run(['git', '-C', str(ROOT), 'ls-tree', '--name-only', f'{base}:packages'],
                               capture_output=True, text=True, check=True).stdout.split()
    except subprocess.CalledProcessError:
        return {}
    out = {}
    for name in names:
        if name.endswith('.json'):
            data = subprocess.run(['git', '-C', str(ROOT), 'show', f'{base}:packages/{name}'], capture_output=True,
                                  text=True, check=True).stdout
            out[name[:-5]] = json.loads(data)
    return out


def check(entries, base, verify_all, allow_local):
    problems = []
    if len(entries) > MAX_PACKAGES:
        problems.append(f'the index has more than {MAX_PACKAGES} packages')
    sources = {}
    for package_id, entry in entries.items():
        problems += check_entry(package_id, entry, allow_local)
        try:
            key = parse_source(entry.get('source'))
        except Problem:
            continue
        if key in sources:
            problems.append(f'{package_id}: {sources[key]} names the same source')
        sources[key] = package_id
    old = base_entries(base) if base else {}
    for package_id, before in old.items():
        now = entries.get(package_id)
        if now is None:
            continue  # a removal delists the package
        if now.get('source') != before.get('source'):
            problems.append(f'{package_id}: the source changed from {before.get("source")}. Remove the entry, '
                            'and add the new source under another ID')
        for version, pin in before.get('versions', {}).items():
            if version in now.get('versions', {}) and now['versions'][version] != pin:
                problems.append(f'{package_id} {version}: a reviewed pin never changes')
    if problems:
        return problems
    for package_id, entry in entries.items():
        for version in entry['versions']:
            known = old.get(package_id, {}).get('versions', {})
            if not verify_all and version in known:
                continue
            try:
                verify_version(package_id, entry, version, entries)
            except Problem as error:
                problems.append(str(error))
            except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
                problems.append(f'{package_id} {version}: {error}')
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    build = commands.add_parser('build', help='write index.json from packages/')
    build.add_argument('--check', action='store_true', help='fail when index.json is not up to date')
    checking = commands.add_parser('check', help='check the entries')
    checking.add_argument('--base', help='the git ref whose pins never change; versions new since it are fetched')
    checking.add_argument('--all', action='store_true', help='fetch every version')
    checking.add_argument('--allow-local', action='store_true', help='accept local sources, for the tests')
    args = parser.parse_args()
    try:
        entries = read_entries()
    except (OSError, ValueError) as error:
        print(f'index: cannot read packages/: {error}', file=sys.stderr)
        return 1
    if args.command == 'build':
        content = render(build_index(entries))
        if args.check:
            if not INDEX.exists() or INDEX.read_text(encoding='utf-8') != content:
                print('index: index.json is not up to date. Run python3 -I tools/index.py build', file=sys.stderr)
                return 1
            return 0
        INDEX.write_text(content, encoding='utf-8')
        return 0
    problems = check(entries, args.base, args.all, args.allow_local)
    for problem in problems:
        print(f'index: {problem}', file=sys.stderr)
    if not problems:
        print(f'index: {len(entries)} packages pass')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
