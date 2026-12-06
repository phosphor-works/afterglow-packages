<!-- SPDX-FileCopyrightText: 2026 Phosphor Works Team -->
<!-- SPDX-License-Identifier: CC0-1.0 -->

# Afterglow packages

This repository is the reviewed index of the Luau packages of [Afterglow](https://github.com/phosphor-works/Afterglow).
Each entry points to the source of a package and pins the versions that a review accepted. The repository holds no
package files.

## Contents

| Path | Contents |
| --- | --- |
| `packages/<id>.json` | One package: its source, kind, name, description, license, homepage and reviewed versions |
| `index.json` | The index that Afterglow reads, generated from `packages/` |
| `tools/index.py` | Builds `index.json`, and checks the entries and the packages that they name |
| `tools/check_package.py` | The rules of a package manifest and of the files that `afterglow pkg add` accepts |
| `tools/test_index.py` | The tests of the tools, with local Git repositories and no network |

## Use

Afterglow reads the published index from
`https://raw.githubusercontent.com/phosphor-works/afterglow-packages/main/index.json`.

```sh
afterglow pkg search WORDS   # find a package
afterglow pkg add ID         # install it by its ID
```

The [package documentation of Afterglow](https://github.com/phosphor-works/Afterglow/blob/main/docs/PACKAGES.md) tells
how indexes, installs and updates work.

## Add a package

1. Publish the package in a public Git repository, and tag each version `vX.Y.Z` with the version of its
   `package.json`. The [package template](https://github.com/phosphor-works/workspace/tree/main/templates/afterglow-package)
   has a check of what `afterglow pkg add` accepts.
2. Add `packages/<id>.json`, with the ID of the package as the file name.
3. Run `python3 -I tools/index.py build` to write `index.json`.
4. Open a pull request. A review reads the code of each new version.

To add a version, add it to `versions` of the entry, and run the build again.

## Entry format

```json
{
  "source": "gh:alice/fmt",
  "kind": "library",
  "name": "Fmt",
  "description": "Formats text for other packages.",
  "license": "MIT",
  "homepage": "https://github.com/alice/fmt",
  "versions": {
    "0.3.1": {"commit": "<40 hex digits>", "tree": "sha256-<64 hex digits>", "permissions": []}
  }
}
```

| Field | Rule |
| --- | --- |
| `source` | `gh:OWNER/REPOSITORY`, `git+https://HOST/PATH`, or an `https` URL of a `.tar`, `.tar.gz`, `.tgz`, `.tar.xz`, `.tar.zst`, `.tar.bz2` or `.zip` archive. No local file. Two entries never name one source. |
| `kind` | `package` or `library`, as the manifest declares |
| `name` | Text of 1 to 64 characters on one line |
| `description` | Text of 1 to 512 characters on one line |
| `license` | An SPDX license expression |
| `homepage` | An `https` URL |
| `versions` | 1 to 256 versions `X.Y.Z`. Each one pins the `commit` of its tag (Git) or the `archiveSha256` of its archive, the `tree` hash of the files that Afterglow installs, and the sorted `permissions` that its manifest declares. |

## Checks

The CI of each pull request runs `python3 -I tools/index.py check --base origin/main`. It fails on any of these:

- An entry that breaks a rule of the entry format.
- A file name that is not the ID of the manifest.
- A source that is not reachable, or a tag `vX.Y.Z` that does not point to the pinned commit.
- Files that do not hash to the pinned tree, as `afterglow pkg add` fetches them.
- A manifest whose version, kind or permissions differ from the entry.
- A dependency in the short form (`"fmt": "^0.3"`) that does not name a library of this index. Afterglow resolves
  the short form through the index that gave the package.
- A package that holds code other than Luau and GLSL, an executable file, or a native or WASM binary.
- Two entries with one source.
- A reviewed pin that changed, or a source that changed. A removal of an entry or a version is allowed: it delists
  the package or the version.
- An `index.json` that is not up to date.

It fetches only the versions that are new since `main`. A push to `main` and a weekly run fetch every version.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

The entries and `index.json` are `CC0-1.0`, and so is `tools/check_package.py`. The other tools and their tests are
`GPL-3.0-or-later`. The texts are in `LICENSES/`.
