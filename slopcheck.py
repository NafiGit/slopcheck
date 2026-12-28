#!/usr/bin/env python3
"""slopcheck: check package names against npm and PyPI before you install them."""

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

__version__ = "0.1.0"

MISSING = "MISSING"
YOUNG = "YOUNG"
ESTABLISHED = "ESTABLISHED"
ERROR = "ERROR"

DEFAULT_MIN_AGE_DAYS = 30
TIMEOUT_SECONDS = 20
USER_AGENT = "slopcheck/" + __version__

NPM_NAME = re.compile(r"(@[A-Za-z0-9~-][A-Za-z0-9._~-]*/)?[A-Za-z0-9~_-][A-Za-z0-9._~!*'()-]*")
PYPI_NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")
CODE_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org", "sr.ht")
REPO_LABELS = ("source", "sourcecode", "repository", "repo", "code", "github", "gitlab")


# ---------------------------------------------------------------- registry data

def fetch_json(url):
    """Return parsed JSON for url, or None if the registry answers 404."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def parse_time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_npm(data):
    times = data.get("time") or {}
    versions = data.get("versions") or {}

    repository = data.get("repository")
    if isinstance(repository, list):
        repository = repository[0] if repository else None
    if isinstance(repository, dict):
        repository = repository.get("url")

    maintainers = data.get("maintainers")
    info = {
        "created": times.get("created"),
        "versions": len(versions),
        "repository": repository if isinstance(repository, str) and repository else None,
        "maintainers": len(maintainers) if isinstance(maintainers, list) else None,
        "missing_reason": None,
    }

    latest = (data.get("dist-tags") or {}).get("latest") or ""
    if "unpublished" in times and not versions:
        info["missing_reason"] = "unpublished from npm, no installable versions"
    elif latest.endswith("-security") and "security-holder" in (info["repository"] or ""):
        info["missing_reason"] = "npm security placeholder, the original package was removed"
    return info


def _is_code_host(url):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.path.startswith("/sponsors"):
        return False
    return any(host == h or host.endswith("." + h) for h in CODE_HOSTS)


def find_pypi_repository(info):
    urls = info.get("project_urls") or {}
    for label, url in urls.items():
        if url and re.sub(r"[^a-z]", "", label.lower()) in REPO_LABELS:
            return url
    for url in list(urls.values()) + [info.get("home_page")]:
        if url and _is_code_host(url):
            return url
    return None


def parse_pypi(data):
    info = data["info"]
    releases = data.get("releases") or {}
    uploads = []
    for files in releases.values():
        for item in files:
            stamp = item.get("upload_time_iso_8601") or item.get("upload_time")
            if stamp:
                uploads.append((parse_time(stamp), stamp))
    return {
        "created": min(uploads)[1] if uploads else None,
        "versions": len(releases),
        "repository": find_pypi_repository(info),
        "maintainers": None,  # the PyPI JSON API does not list maintainers
        "missing_reason": None,
    }


# ---------------------------------------------------------------------- verdict

def decide_verdict(age_days, min_age_days):
    return YOUNG if age_days < min_age_days else ESTABLISHED


def check_package(name, ecosystem, min_age_days=DEFAULT_MIN_AGE_DAYS, now=None):
    """Check one package. Never raises for network or parse problems."""
    result = {
        "name": name,
        "ecosystem": ecosystem,
        "verdict": ERROR,
        "age_days": None,
        "versions": None,
        "repository": None,
        "created": None,
        "maintainers": None,
        "detail": None,
    }
    pattern = NPM_NAME if ecosystem == "npm" else PYPI_NAME
    if not pattern.fullmatch(name):
        result["detail"] = "not a valid %s package name" % ecosystem
        return result

    try:
        if ecosystem == "npm":
            url = "https://registry.npmjs.org/" + urllib.parse.quote(name, safe="@")
        else:
            url = "https://pypi.org/pypi/%s/json" % urllib.parse.quote(name, safe="")
        data = fetch_json(url)
        if data is None:
            result["verdict"] = MISSING
            result["detail"] = "not found in registry"
            return result

        info = parse_npm(data) if ecosystem == "npm" else parse_pypi(data)
        for key in ("versions", "repository", "created", "maintainers"):
            result[key] = info[key]

        if info["missing_reason"]:
            result["verdict"] = MISSING
            result["detail"] = info["missing_reason"]
            return result
        if not info["created"]:
            result["detail"] = "registry gave no creation or upload date"
            return result

        now = now or datetime.now(timezone.utc)
        result["age_days"] = max(0, (now - parse_time(info["created"])).days)
        result["verdict"] = decide_verdict(result["age_days"], min_age_days)
    except urllib.error.HTTPError as exc:
        result["detail"] = "registry returned HTTP %s" % exc.code
    except OSError as exc:  # URLError, timeouts, connection resets
        result["detail"] = "network failure: %s" % getattr(exc, "reason", exc)
    except Exception as exc:  # malformed responses must not produce a traceback
        result["detail"] = "could not read registry response (%s)" % type(exc).__name__
    return result


def exit_code(results):
    return 0 if all(r["verdict"] == ESTABLISHED for r in results) else 1


# ------------------------------------------------------------------ input files

def parse_requirements(text):
    """Return (names, skipped_lines) from requirements.txt content."""
    names, skipped = [], []
    text = re.sub(r"\\\r?\n", " ", text)  # join continued lines
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        if line.startswith("--hash"):
            continue
        match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)$", line)
        # What follows a name must be extras, a version, a marker or an option.
        if match and (not match.group(2) or match.group(2)[0] in "[<>=!~;(-"):
            names.append(match.group(1))
        else:
            skipped.append(line)
    return names, skipped


def parse_package_json(text):
    """Return (names, skipped_entries) from package.json content."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("top level is not an object")
    names, skipped = [], []
    for section in ("dependencies", "devDependencies"):
        deps = data.get(section) or {}
        if not isinstance(deps, dict):
            raise ValueError("%s is not an object" % section)
        for name, spec in deps.items():
            spec = spec if isinstance(spec, str) else ""
            if spec.startswith("npm:"):  # alias: check the package really installed
                target = spec[4:]
                at = target.rfind("@")
                names.append(target[:at] if at > 0 else target)
            elif ":" in spec or "/" in spec:  # file:, git, URL, workspace:, owner/repo
                skipped.append("%s: %s" % (name, spec))
            else:
                names.append(name)
    return names, skipped


def read_dependency_file(path):
    with open(path, encoding="utf-8-sig") as handle:
        text = handle.read()
    if path.lower().endswith(".json"):
        names, skipped = parse_package_json(text)
        return "npm", names, skipped
    names, skipped = parse_requirements(text)
    return "pypi", names, skipped


# ----------------------------------------------------------------------- output

def clean(value):
    """Strip control characters so registry data cannot drive the terminal."""
    return "".join(c if c.isprintable() else "?" for c in str(value))


def summarize(results):
    counts = {v: 0 for v in (ESTABLISHED, YOUNG, MISSING, ERROR)}
    for result in results:
        counts[result["verdict"]] += 1
    parts = ", ".join("%d %s" % (n, v) for v, n in counts.items())
    return "%d checked: %s" % (len(results), parts)


def format_line(result, color=False):
    verdict = result["verdict"]
    label = "%-11s" % verdict
    if color:
        code = {ESTABLISHED: "32", YOUNG: "33"}.get(verdict, "31")
        label = "\033[%sm%s\033[0m" % (code, label)
    line = "%s %s:%s" % (label, result["ecosystem"], clean(result["name"]))
    if result["age_days"] is not None:
        line += "  age %d days, %d versions, %s" % (
            result["age_days"],
            result["versions"],
            clean(result["repository"] or "no repository"),
        )
        count = result["maintainers"]
        if count is not None:
            line += ", %d maintainer%s" % (count, "" if count == 1 else "s")
    if result["detail"]:
        line += "  (%s)" % clean(result["detail"])
    return line


def render_html(results, min_age_days, generated=None):
    generated = generated or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    esc = lambda value: html.escape("-" if value is None else str(value), quote=True)
    rows = []
    for r in results:
        repository = r["repository"]
        if repository is None and r["age_days"] is not None:
            repository = "no repository"
        rows.append(
            "<tr><td><span class='badge %s'>%s</span></td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
            % (
                esc(r["verdict"].lower()),
                esc(r["verdict"]),
                esc(r["name"]),
                esc(r["ecosystem"]),
                esc(r["age_days"]),
                esc(r["versions"]),
                esc(repository),
                esc(r["detail"]),
            )
        )
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>slopcheck report</title>
<style>
body {{ margin: 0; padding: 32px 20px; background: #0f1014; color: #e8e6df;
       font: 15px/1.5 system-ui, sans-serif; }}
main {{ max-width: 1100px; margin: 0 auto; }}
h1 {{ color: #d4af37; margin: 0 0 4px; }}
p {{ color: #a9a69c; }}
.wrap {{ overflow-x: auto; border: 1px solid #3a3420; border-radius: 8px; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ padding: 10px 12px; text-align: left; vertical-align: top;
         border-bottom: 1px solid #25262d; }}
th {{ color: #d4af37; font-weight: 600; background: #17181e; }}
td {{ overflow-wrap: anywhere; }}
.badge {{ display: inline-block; padding: 2px 9px; border-radius: 999px; white-space: nowrap;
         border: 1px solid; font-size: 12px; font-weight: 700; }}
.established {{ color: #d4af37; border-color: #d4af37; }}
.young {{ color: #111; background: #d4af37; border-color: #d4af37; }}
.missing {{ color: #fff; background: #a32d2d; border-color: #e06060; }}
.error {{ color: #ff9a8a; border-color: #ff9a8a; }}
</style>
</head>
<body>
<main>
<h1>slopcheck report</h1>
<p>{summary}<br>Minimum age: {min_age} days. Generated {generated}.</p>
<div class="wrap">
<table>
<thead><tr><th>Verdict</th><th>Package</th><th>Ecosystem</th><th>Age (days)</th><th>Versions</th><th>Repository</th><th>Note</th></tr></thead>
<tbody>
{rows}
</tbody>
</table>
</div>
<p>Age is a signal, not proof. Check the maintainer and repository before installing.</p>
</main>
</body>
</html>
""".format(
        summary=esc(summarize(results)),
        min_age=esc(min_age_days),
        generated=esc(generated),
        rows="\n".join(rows),
    )


# -------------------------------------------------------------------------- CLI

def non_negative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return number


def build_parser():
    parser = argparse.ArgumentParser(
        prog="slopcheck",
        description="Check package names against npm and PyPI before installing them.",
    )
    parser.add_argument("names", nargs="*", metavar="NAME")
    parser.add_argument("--ecosystem", choices=("npm", "pypi"), default="npm",
                        help="registry for NAME arguments (default: npm)")
    parser.add_argument("--file", action="append", default=[], metavar="PATH",
                        help="package.json or requirements.txt (repeatable)")
    parser.add_argument("--min-age-days", type=non_negative,
                        default=DEFAULT_MIN_AGE_DAYS, metavar="N",
                        help="younger packages are YOUNG (default: %(default)s)")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--html", metavar="PATH", help="also write an HTML report")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)  # exits 2 on bad usage

    targets = [(args.ecosystem, name) for name in args.names]
    for path in args.file:
        try:
            ecosystem, names, skipped = read_dependency_file(path)
        except (OSError, ValueError) as exc:
            parser.error("cannot read %s: %s" % (path, exc))
        for entry in skipped:
            print("slopcheck: warning: %s: not checked: %s" % (clean(path), clean(entry)),
                  file=sys.stderr)
        targets.extend((ecosystem, name) for name in names)

    targets = list(dict.fromkeys(targets))
    if not targets:
        parser.error("no package names to check")

    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    results = []
    for ecosystem, name in targets:
        result = check_package(name, ecosystem, args.min_age_days)
        results.append(result)
        if not args.json:
            print(format_line(result, color), flush=True)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        print(summarize(results))

    if args.html:
        try:
            with open(args.html, "w", encoding="utf-8", errors="replace") as handle:
                handle.write(render_html(results, args.min_age_days))
        except OSError as exc:
            print("slopcheck: error: cannot write report: %s" % exc, file=sys.stderr)
            return 2

    return exit_code(results)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
