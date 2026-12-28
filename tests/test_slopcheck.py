"""Offline tests: urllib is mocked, no network is used."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import slopcheck  # noqa: E402

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def iso(days_ago, base=NOW):
    return (base - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def npm_doc(days_ago=400, base=NOW):
    return {
        "time": {"created": iso(days_ago, base)},
        "versions": {"1.0.0": {}, "1.1.0": {}},
        "repository": {"type": "git", "url": "git+https://github.com/x/y.git"},
        "maintainers": [{"name": "a"}],
    }


def pypi_doc():
    return {
        "info": {"project_urls": {"Docs": "https://example.org",
                                  "Source": "https://github.com/x/y"}},
        "releases": {
            "1.0": [{"upload_time_iso_8601": iso(10)},
                    {"upload_time_iso_8601": iso(100)}],
            "2.0": [{"upload_time": "2029-12-31T00:00:00"}],
        },
    }


def fake_urlopen(routes):
    """routes maps URL to a dict (JSON body), bytes, or an exception."""
    def opener(request, timeout=None):
        outcome = routes.get(request.full_url, 404)
        if outcome == 404:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
        if isinstance(outcome, BaseException):
            raise outcome
        body = outcome if isinstance(outcome, bytes) else json.dumps(outcome).encode()
        return io.BytesIO(body)
    return mock.patch("urllib.request.urlopen", side_effect=opener)


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = slopcheck.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


NPM = "https://registry.npmjs.org/"


class VerdictTests(unittest.TestCase):
    def check(self, days_ago, minimum=30):
        with fake_urlopen({NPM + "p": npm_doc(days_ago)}):
            return slopcheck.check_package("p", "npm", minimum, now=NOW)

    def test_age_boundary(self):
        self.assertEqual(self.check(29)["verdict"], "YOUNG")
        self.assertEqual(self.check(30)["verdict"], "ESTABLISHED")
        self.assertEqual(self.check(30, minimum=31)["verdict"], "YOUNG")

    def test_404_is_missing(self):
        for ecosystem in ("npm", "pypi"):
            with fake_urlopen({}):
                result = slopcheck.check_package("nope", ecosystem)
            self.assertEqual(result["verdict"], "MISSING")
            self.assertIsNone(result["age_days"])

    def test_failures_become_error(self):
        url = NPM + "p"
        cases = [
            urllib.error.URLError("no route"),
            urllib.error.HTTPError(url, 500, "boom", {}, None),
            TimeoutError(),
            b"not json",
            b"[1, 2]",
            {"time": {"created": "garbage"}, "versions": {"1": {}}},
            {"versions": {}},
        ]
        for outcome in cases:
            with fake_urlopen({url: outcome}):
                result = slopcheck.check_package("p", "npm")
            self.assertEqual(result["verdict"], "ERROR", outcome)
            self.assertTrue(result["detail"])

    def test_invalid_name_makes_no_request(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            for name in ("..", "a/b", "bad name", "x?y"):
                self.assertEqual(slopcheck.check_package(name, "npm")["verdict"], "ERROR")
                self.assertEqual(slopcheck.check_package(name, "pypi")["verdict"], "ERROR")
        urlopen.assert_not_called()

    def test_scoped_name_is_encoded(self):
        with fake_urlopen({NPM + "@scope%2Fpkg": npm_doc()}):
            result = slopcheck.check_package("@scope/pkg", "npm", now=NOW)
        self.assertEqual(result["verdict"], "ESTABLISHED")


class ParseTests(unittest.TestCase):
    def test_npm(self):
        info = slopcheck.parse_npm(npm_doc(400))
        self.assertEqual(info["versions"], 2)
        self.assertEqual(info["maintainers"], 1)
        self.assertEqual(info["created"], iso(400))
        self.assertEqual(info["repository"], "git+https://github.com/x/y.git")

    def test_npm_security_holder_and_unpublished_are_missing(self):
        holder = {
            "time": {"created": iso(900)},
            "dist-tags": {"latest": "0.0.1-security"},
            "versions": {"0.0.1-security": {}},
            "repository": {"url": "git+https://github.com/npm/security-holder.git"},
        }
        gone = {"time": {"created": iso(900), "unpublished": {}}}
        for doc in (holder, gone):
            with fake_urlopen({NPM + "p": doc}):
                result = slopcheck.check_package("p", "npm", now=NOW)
            self.assertEqual(result["verdict"], "MISSING")

    def test_pypi(self):
        info = slopcheck.parse_pypi(pypi_doc())
        self.assertEqual(info["created"], iso(100))  # earliest file wins
        self.assertEqual(info["versions"], 2)
        self.assertEqual(info["repository"], "https://github.com/x/y")

    def test_pypi_repository_fallbacks(self):
        find = slopcheck.find_pypi_repository
        self.assertEqual(find({"home_page": "https://gitlab.com/a/b"}),
                         "https://gitlab.com/a/b")
        self.assertIsNone(find({"home_page": "https://example.org"}))
        self.assertIsNone(find({"project_urls": {
            "Funding": "https://github.com/sponsors/a"}}))
        self.assertIsNone(find({"home_page": "https://github.com.evil.example/a"}))

    def test_pypi_without_files_is_error(self):
        url = "https://pypi.org/pypi/p/json"
        with fake_urlopen({url: {"info": {}, "releases": {"1.0": []}}}):
            self.assertEqual(slopcheck.check_package("p", "pypi")["verdict"], "ERROR")

    def test_requirements(self):
        text = (
            "# comment\n"
            "requests==2.31.0  # pinned\n"
            "uvicorn[standard]>=0.20\n"
            "django ~= 4.2 ; python_version > '3.8'\n"
            "numpy\n"
            "flask==3.0 \\\n    --hash=sha256:abc\n"
            "-r other.txt\n"
            "-e .\n"
            "./local/pkg\n"
            "https://example.org/pkg.tar.gz\n"
            "git+https://github.com/a/b.git\n"
            "thing @ https://example.org/thing.whl\n"
        )
        names, skipped = slopcheck.parse_requirements(text)
        self.assertEqual(names, ["requests", "uvicorn", "django", "numpy", "flask"])
        self.assertEqual(len(skipped), 6)

    def test_package_json(self):
        text = json.dumps({
            "dependencies": {"express": "^4", "alias": "npm:@scope/real@1.0",
                             "local": "file:../x", "fork": "owner/repo"},
            "devDependencies": {"jest": "*"},
            "peerDependencies": {"ignored": "1"},
        })
        names, skipped = slopcheck.parse_package_json(text)
        self.assertEqual(names, ["express", "@scope/real", "jest"])
        self.assertEqual(len(skipped), 2)


class CliTests(unittest.TestCase):
    def setUp(self):
        real_now = datetime.now(timezone.utc)
        self.routes = {NPM + "old": npm_doc(400, real_now),
                       NPM + "new": npm_doc(1, real_now)}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = temp.name

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_exit_codes(self):
        with fake_urlopen(self.routes):
            self.assertEqual(run_cli(["old"])[0], 0)
            self.assertEqual(run_cli(["old", "new"])[0], 1)
            self.assertEqual(run_cli(["old", "gone"])[0], 1)
            self.assertEqual(run_cli(["bad name"])[0], 1)  # ERROR

    def test_usage_errors_exit_2(self):
        for argv in ([], ["--ecosystem", "gem", "x"], ["--min-age-days", "-1", "x"],
                     ["--file", os.path.join(self.tmp, "absent.txt")],
                     ["--file", self.write("package.json", "{broken")]):
            self.assertEqual(run_cli(argv)[0], 2, argv)

    def test_human_output_has_no_color_when_piped(self):
        with fake_urlopen(self.routes):
            out = run_cli(["old", "gone"])[1]
        self.assertNotIn("\033", out)
        self.assertIn("2 checked: 1 ESTABLISHED, 0 YOUNG, 1 MISSING, 0 ERROR", out)

    def test_json_and_file_input(self):
        path = self.write("package.json",
                          '{"dependencies": {"old": "1"}, "devDependencies": {"new": "1"}}')
        with fake_urlopen(self.routes):
            code, out, _ = run_cli(["--json", "--file", path])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual([r["verdict"] for r in data], ["ESTABLISHED", "YOUNG"])
        for key in ("name", "ecosystem", "verdict", "age_days", "versions",
                    "repository", "created"):
            self.assertIn(key, data[0])

    def test_requirements_file_uses_pypi(self):
        path = self.write("requirements.txt", "ghost==1.0\n-r more.txt\n")
        with fake_urlopen({}):
            code, out, err = run_cli(["--file", path])
        self.assertEqual(code, 1)
        self.assertIn("pypi:ghost", out)
        self.assertIn("not checked: -r more.txt", err)

    def test_html_report_is_written(self):
        path = os.path.join(self.tmp, "r.html")
        with fake_urlopen(self.routes):
            run_cli(["--html", path, "old"])
        with open(path, encoding="utf-8") as handle:
            page = handle.read()
        self.assertIn("class='badge established'", page)
        self.assertNotIn("<script", page)


class EscapingTests(unittest.TestCase):
    def test_html_and_terminal_escaping(self):
        doc = npm_doc(400)
        doc["repository"] = {"url": "<script>alert('x')</script>\033[2J"}
        with fake_urlopen({NPM + "p": doc}):
            result = slopcheck.check_package("p", "npm", now=NOW)
        page = slopcheck.render_html([result], 30)
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;alert(&#x27;x&#x27;)", page)
        self.assertNotIn("\033", slopcheck.format_line(result))
        result["name"] = "<img src=x>"
        self.assertNotIn("<img", slopcheck.render_html([result], 30))


if __name__ == "__main__":
    unittest.main()
