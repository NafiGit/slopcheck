# slopcheck

Check package names against npm and PyPI before you install them.

## The problem

AI coding assistants sometimes suggest packages that do not exist. The name looks plausible, so it gets copied into an install command, a `package.json` or a `requirements.txt`. An attacker who notices a commonly invented name can register it and publish malicious code under it. This is called **slopsquatting**.

Checking that a package exists is not enough. A name that was invented yesterday and registered today exists, and installs without complaint. **Age matters**: a package first published very recently deserves a closer look before you trust it, especially if an AI suggested the name.

slopcheck asks the public registry two questions: does this name exist, and how long has it existed?

## Install

Python 3 and the standard library are all you need. There are no dependencies.

```sh
git clone https://github.com/NafiGit/slopcheck
cd slopcheck
python3 slopcheck.py --help
```

## Usage

```
python3 slopcheck.py [--ecosystem npm|pypi] [--min-age-days N] [--json] [--html report.html] [--file PATH] NAME [NAME...]
```

`--ecosystem` applies to names given on the command line and defaults to `npm`. `--min-age-days` defaults to 30.

### npm

```sh
python3 slopcheck.py express @types/node
```

### PyPI

```sh
python3 slopcheck.py --ecosystem pypi requests flask
```

### package.json

Reads `dependencies` and `devDependencies`. Aliases such as `"x": "npm:real-name@1"` are checked under the real name.

```sh
python3 slopcheck.py --file package.json
```

### requirements.txt

Reads package names and ignores version pins, extras, markers and comments. Any file passed to `--file` that does not end in `.json` is read this way.

```sh
python3 slopcheck.py --file requirements.txt
```

Entries that cannot be looked up by name (local paths, URLs, Git dependencies, `-r` includes, editable installs, pip options) are **not checked**. slopcheck prints a warning for each on stderr, and they do not change the exit code. Run included requirements files separately.

### JSON

```sh
python3 slopcheck.py --json --ecosystem pypi requests
```

Prints a list of objects with `name`, `ecosystem`, `verdict`, `age_days`, `versions`, `repository`, `created`, `maintainers` (npm only) and `detail`.

### HTML report

```sh
python3 slopcheck.py --html report.html --file package.json
```

Writes a single self-contained file with no JavaScript and no external assets.

### CI gate

The exit code is non-zero when anything needs attention, so a plain step fails the build. For example, in GitHub Actions, with slopcheck copied into `tools/slopcheck/`:

```yaml
- name: Check dependency names
  run: python3 tools/slopcheck/slopcheck.py --min-age-days 60 --file requirements.txt
```

Run this step **before** `pip install` or `npm install`. Installing can execute code from a package.

## Verdicts

| Verdict | Meaning | Exit code |
|---|---|---|
| `ESTABLISHED` | First published at least `--min-age-days` ago | 0 |
| `YOUNG` | First published more recently than that | 1 |
| `MISSING` | Not in the registry. Also used for unpublished npm packages and npm security placeholders | 1 |
| `ERROR` | Network failure, unreadable response, invalid name or no publish date | 1 |

Exit code 0 means every checked package is `ESTABLISHED`. Exit code 2 means a usage error, such as a bad option, an unreadable input file, no package names, or a report that could not be written.

## Limits

- **Age is a signal, not proof.** An old package can be malicious or compromised, and an attacker can register a name and wait. `ESTABLISHED` does not mean safe.
- **Check the maintainer and repository** yourself. The repository link is whatever the publisher declared; slopcheck does not verify it.
- **A young package can be legitimate.** New projects are published every day. `YOUNG` means "look before installing".
- It checks only the names you give it, not transitive dependencies or lock files.
- It does not detect typos of popular names or scan package contents.
- It queries the public npm and PyPI registries only. Private packages will show as `MISSING`, or match an unrelated public package with the same name.
- PyPI age comes from the earliest file still listed, so deleted releases can make a project look younger than it is.

## Screenshots

![slopcheck output for established packages](docs/screenshot-established.png)

![slopcheck output flagging a missing package](docs/screenshot-flagged.png)

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests mock all HTTP and run offline.

## License

MIT. See [LICENSE](LICENSE).
