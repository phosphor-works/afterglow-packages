#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Phosphor Works Team
# SPDX-License-Identifier: CC0-1.0
"""Check an Afterglow package as `afterglow pkg add` checks it.

  python3 .github/check-package.py [--tag vX.Y.Z] [DIR]

It reads package.json and each file of the package, and fails on what the
installer refuses:

- a manifest field that breaks its rule, the dependencies included
- an executable file, a native or WASM binary, or a script with #!
- code of a kind other than Luau and GLSL
- a path, a file count or a size past the limits of the installer

At the top of a Git repository, it checks the files that Git tracks, as the
installer does. Elsewhere, it checks the files in DIR. With --tag, the tag
must be v followed by the version of package.json.

The rules and limits follow these files. Change this check when they change:

- phosphor-libs, libs/phosphor-packages/src/: appprofile.cpp, manifest.cpp,
  staging.cpp, version.cpp and gitfetcher.cpp, and the Limits in
  include/PhosphorPackages/AppProfile.h
- Afterglow, afterglow/src/scripting/: PackageInstall.cpp (the code suffixes),
  ScriptPackage.cpp (name, description, permissions and dependencies) and
  ScriptNames.h (unprintable characters)
"""

import argparse
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
from pathlib import Path

ID = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_-]{0,63}')
PART = r'(0|[1-9][0-9]{0,5})'
VERSION = re.compile(rf'{PART}\.{PART}\.{PART}')
PARTIAL = re.compile(rf'{PART}(?:\.{PART})?(?:\.{PART})?')
MAX_PART = 999999
API_VERSION = 1
PERMISSIONS = ['terminal.read', 'terminal.input', 'process', 'files.read', 'open_url', 'mux', 'mux.agent', 'remote']
# The code that Afterglow runs, in the order of its profile.
CODE = ['.luau', '.glsl', '.frag', '.vert']
# Each kind of code that the installer knows. A package holds only the kinds in CODE.
FOREIGN = {'.so', '.dll', '.dylib', '.exe', '.wasm', '.o', '.a', '.bin', '.elf', '.lua', '.py', '.sh', '.bash',
           '.zsh', '.fish', '.pl', '.rb', '.js', '.mjs', '.cjs', '.ts', '.php', '.jar', '.class', '.spv',
           '.luau', '.qml', '.glsl', '.frag', '.vert', '.comp', '.geom', '.tesc', '.tese', '.hlsl', '.wgsl'}
REFUSED = FOREIGN - set(CODE)
# ELF, Mach-O (both byte orders, and the universal form) and WASM.
# portable_executable() finds a PE program.
SIGNATURES = [b'\x7fELF', b'\xfe\xed\xfa\xce', b'\xfe\xed\xfa\xcf', b'\xce\xfa\xed\xfe', b'\xcf\xfa\xed\xfe',
              b'\xca\xfe\xba\xbe', b'\0asm']
MAX_FILES = 1024
MAX_FILE = 4 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_ENTRIES = 8192
MAX_DEPTH = 16
MAX_NAME_BYTES = 255
MAX_MANIFEST = 64 * 1024
MAX_DEPENDENCIES = 32
MAX_SOURCE = 512
MAX_NAME = 64
MAX_TEXT = 512
TEXT_RULE = ('text of 1 to {} UTF-16 units, with no control characters, line or paragraph separators or '
             'bidirectional controls')


def utf16(text):
    """The length of text in UTF-16 units, as Qt counts it."""
    return len(text.encode('utf-16-le', 'surrogatepass')) // 2


def unprintable(c):
    u = ord(c)
    return (u < 0x20 or 0x7f <= u < 0xa0 or u in (0x061c, 0x200e, 0x200f, 0x2028, 0x2029)
            or 0x202a <= u <= 0x202e or 0x2066 <= u <= 0x2069)


def one_line(value, limit):
    return (isinstance(value, str) and value.strip() != '' and utf16(value) <= limit
            and not any(unprintable(c) for c in value))


def shown(text):
    return str(text)[:64]


def next_version(v, parts):
    """The first version above each version that starts with the first parts of v, or None."""
    major, minor, patch = v
    if parts == 1:
        return None if major >= MAX_PART else (major + 1, 0, 0)
    if parts == 2:
        return next_version(v, 1) if minor >= MAX_PART else (major, minor + 1, 0)
    return next_version(v, 2) if patch >= MAX_PART else (major, minor, patch + 1)


def range_error(text):
    """Why text is not a version range, or None. It follows VersionRange::parse."""
    def fail(why):
        return f'the version range "{text[:64]}" {why}'
    trimmed = ' '.join(text.split())
    if not trimmed or utf16(trimmed) > 128:
        return fail('must have 1 to 128 characters')
    comparators = trimmed.split(' ')
    if len(comparators) > 4:
        return fail('has more than 4 comparators')
    for comparator in comparators:
        if comparator == '*':
            if len(comparators) != 1:
                return fail('joins * with another comparator')
            continue
        op = next((o for o in ('>=', '<=', '>', '<', '=', '^', '~') if comparator.startswith(o)), '')
        match = PARTIAL.fullmatch(comparator[len(op):])
        if not match:
            return fail(f'has the comparator "{comparator[:32]}", which is not a version with an optional '
                        '>=, >, <=, <, =, ^ or ~')
        parts = sum(1 for g in match.groups() if g is not None)
        v = tuple(int(g or 0) for g in match.groups())
        if op == '>' and parts < 3 and next_version(v, parts) is None:
            return fail('contains no version')
    return None


def stays_in_package(path):
    """Whether a dependency path is relative and stays in the package, after QDir::cleanPath."""
    if not isinstance(path, str) or not path:
        return False
    clean = posixpath.normpath(path)
    return not (clean.startswith(('/', ':', '../')) or clean in ('.', '..') or '\\' in clean)


def check_dependency(dep, value, own_id):
    if not ID.fullmatch(dep):
        return f'dependency {shown(dep)} must be a package ID'
    if dep == own_id:
        return 'a package cannot depend on itself'
    if isinstance(value, str):
        # The short form: a version range of a library of the package index that gave the package.
        why = range_error(value or '*')
        return f'dependency {dep}: {why}' if why else None
    if not isinstance(value, dict):
        return f'dependency {dep} must be a version range or an object'
    if ('path' in value) == ('source' in value):
        return f'dependency {dep} needs either a source or a path'
    version = value.get('version')
    if 'path' in value:
        if not stays_in_package(value['path']) or not isinstance(version, str) or not VERSION.fullmatch(version):
            return f'dependency {dep} needs a path in the package and an exact version'
        return None
    source = value['source']
    if not isinstance(source, str) or not source or utf16(source) > MAX_SOURCE:
        return f'dependency {dep} needs a source of 1 to {MAX_SOURCE} characters'
    if version is not None and not isinstance(version, str):
        return f'dependency {dep} needs a source and a version range, as text'
    why = range_error(version or '*')
    return f'dependency {dep}: {why}' if why else None


def check_manifest(manifest, problems):
    """Adds each problem of the manifest. Returns the version when it is valid, or None."""
    if not isinstance(manifest, dict):
        problems.append('package.json is not a JSON object')
        return None
    own_id = manifest.get('id')
    if not isinstance(own_id, str) or not ID.fullmatch(own_id):
        problems.append('id must be 1 to 64 letters, digits, _ and -, and must not start with -')
    version = manifest.get('version')
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        problems.append('version must be X.Y.Z: three numbers of 1 to 6 digits, with no leading zero')
        version = None
    api_version = manifest.get('api_version')
    # Qt compares JSON numbers as doubles, so 1.0 is equal to 1.
    if isinstance(api_version, bool) or not isinstance(api_version, (int, float)) or api_version != API_VERSION:
        problems.append(f'api_version must be {API_VERSION}')
    kind = manifest.get('kind', 'package')
    if kind not in ('package', 'library'):
        problems.append('kind must be "package" or "library"')
    for key, limit in (('name', MAX_NAME), ('description', MAX_TEXT)):
        if key in manifest and not one_line(manifest[key], limit):
            problems.append(f'{key} must be {TEXT_RULE.format(limit)}')
    permissions = manifest.get('permissions', {})
    if not isinstance(permissions, dict):
        problems.append('permissions must map each permission to the reason that the package needs it')
        permissions = {}
    if kind == 'library' and permissions:
        problems.append('a library declares no permissions: it runs with the permissions of the package '
                        'that requires it')
    for name, reason in permissions.items():
        if name not in PERMISSIONS:
            problems.append(f'permission {shown(name)} is unknown. The permissions are {", ".join(PERMISSIONS)}')
        elif not one_line(reason, MAX_TEXT):
            problems.append(f'the reason of permission {name} must be {TEXT_RULE.format(MAX_TEXT)}')
    dependencies = manifest.get('dependencies', {})
    if not isinstance(dependencies, dict):
        problems.append('dependencies must map package IDs to a source or a path, and a version')
        dependencies = {}
    if len(dependencies) > MAX_DEPENDENCIES:
        problems.append(f'a package has at most {MAX_DEPENDENCIES} dependencies')
    for dep, value in dependencies.items():
        if why := check_dependency(dep, value, own_id):
            problems.append(why)
    return version


def read_manifest(root, problems):
    """Checks package.json. Returns its version when it is valid, or None."""
    try:
        data = (root / 'package.json').read_bytes()
    except OSError:
        problems.append('the package has no readable package.json')
        return None
    if len(data) > MAX_MANIFEST:
        problems.append('package.json is larger than 64 KiB')
        return None

    def no_constant(name):
        raise ValueError(name)
    try:
        manifest = json.loads(data.decode('utf-8'), parse_constant=no_constant)
    except ValueError:
        manifest = None
    return check_manifest(manifest, problems)


def portable_executable(data):
    """Whether data is a PE program: MZ, and PE\\0\\0 at the offset that its header gives."""
    if not data.startswith(b'MZ') or len(data) < 0x40:
        return False
    offset = int.from_bytes(data[0x3c:0x40], 'little')
    return offset <= len(data) - 4 and data[offset:offset + 4] == b'PE\0\0'


def check_file(relative, data, executable):
    """Why the installer refuses the file, or None. It follows AppProfile::checkFile."""
    if executable:
        return f'{relative} is executable, and a package holds no programs'
    if any(data.startswith(s) for s in SIGNATURES) or portable_executable(data):
        return f'{relative} is a native or WASM binary, and a package holds no compiled code'
    if data.startswith(b'#!'):
        return f'{relative} is a script with #!, and a package holds no programs'
    if any(relative.lower().endswith(suffix) for suffix in REFUSED):
        return f'{relative} is code of a kind that a package cannot hold. Its code is {", ".join(CODE)} files only'
    return None


def path_error(relative):
    """Why the installer refuses the path, or None. It follows Staging::check."""
    parts = relative.split('/')
    if not relative or relative.startswith('/'):
        why = 'is not relative to the package'
    elif any(ord(c) < 0x20 or ord(c) == 0x7f or c == '\\' for c in relative):
        why = 'holds a control character or a backslash'
    elif len(parts) > MAX_DEPTH:
        why = f'is deeper than {MAX_DEPTH} directories'
    elif any(part in ('', '.', '..') for part in parts):
        why = 'leaves the package or has an empty part'
    elif any(len(part.encode('utf-8', 'surrogateescape')) > MAX_NAME_BYTES for part in parts):
        why = f'has a name longer than {MAX_NAME_BYTES} bytes'
    else:
        return None
    return f'the path "{relative[:128]}" {why}'


def git_entries(root):
    """The entries that Git tracks as (path, kind), or None when root is not the top of a Git repository.

    The kind is 'file', 'executable', or 'other' for a link or a submodule.
    """
    def git(*args):
        result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, timeout=60)
        return result.stdout if result.returncode == 0 else None
    try:
        top = git('rev-parse', '--show-toplevel')
        if top is None or Path(os.fsdecode(top.strip())).resolve() != root.resolve():
            return None
        listing = git('ls-files', '-s', '-z')
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listing is None:
        return None
    entries = []
    for record in listing.split(b'\0'):
        if not record:
            continue
        info, _, path = record.partition(b'\t')
        kind = {b'100644': 'file', b'100755': 'executable'}.get(info.split(b' ')[0], 'other')
        entries.append((os.fsdecode(path), kind))
    return entries


def walk_entries(root):
    """The entries in root as (path, kind), with no .git directory."""
    entries = []
    for directory, dirs, names in os.walk(root):
        dirs.sort()
        links = [d for d in dirs if os.path.islink(os.path.join(directory, d))]
        for name in sorted(names) + links:
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                kind = 'executable' if info.st_mode & stat.S_IXUSR else 'file'
            else:
                kind = 'other'
            entries.append((path.relative_to(root).as_posix(), kind))
        dirs[:] = [d for d in dirs if d != '.git' and d not in links]
    return entries


def check_files(root, problems):
    entries = git_entries(root)
    if entries is None:
        entries = walk_entries(root)
    files = 0
    total = 0
    for count, (relative, kind) in enumerate(entries, 1):
        if count > MAX_ENTRIES:
            problems.append(f'the source has more than {MAX_ENTRIES} entries')
            return
        # A link or a submodule counts as an entry, and the installer leaves it out.
        if kind == 'other':
            continue
        if why := path_error(relative):
            problems.append(why)
            continue
        # Repository files (.github, .gitignore) are not part of the package.
        if any(part.startswith('.') for part in relative.split('/')):
            continue
        if files >= MAX_FILES:
            problems.append(f'the package has more than {MAX_FILES} files')
            return
        path = root / relative
        try:
            size = path.lstat().st_size
        except OSError:
            continue
        if size > MAX_FILE:
            problems.append(f'the path "{relative[:128]}" is larger than {MAX_FILE} bytes')
            continue
        if total + size > MAX_TOTAL:
            problems.append(f'the package is larger than {MAX_TOTAL} bytes')
            return
        files += 1
        total += size
        if why := check_file(relative, path.read_bytes(), kind == 'executable'):
            problems.append(why)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('directory', nargs='?', default='.')
    parser.add_argument('--tag', default='')
    args = parser.parse_args()
    root = Path(args.directory)
    problems = []
    version = read_manifest(root, problems)
    if args.tag and (version is None or args.tag != 'v' + version):
        problems.append(f'the tag {args.tag} and the version of package.json differ')
    check_files(root, problems)
    for problem in problems:
        print(f'check-package: {problem}', file=sys.stderr)
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
