"""Offline tests for the public post checker. Run with python3 -B test-grok-x.py."""

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit


sys.path.insert(0, str(Path(__file__).parent / "claude/skills/grok-x/scripts"))
import posts


URL = "https://x.com/Researcher/status/123"


def fixture(**overrides):
    data = {
        "url": URL,
        "author_url": "https://x.com/Researcher",
        "html": (
            '<blockquote><p>A &amp; B<br>Under review… '
            '<a href="https://t.co/source">article</a></p>'
            '&mdash; Example <a href="' + URL + '?ref_src=embed">May 6, 2026</a>'
            '</blockquote>'
        ),
    }
    data.update(overrides)
    return io.BytesIO(json.dumps(data).encode())


def run_check(urls, *responses):
    opener = Mock()
    opener.open.side_effect = responses
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        code = posts.main(urls, opener)
    return code, [json.loads(line) for line in out.getvalue().splitlines()], err.getvalue(), opener


class PublicPosts(unittest.TestCase):
    def test_duplicates_and_tracking_never_leave_the_machine(self):
        links = [URL + "?s=19", "https://twitter.com/researcher/status/123/photo/1",
                 "https://x.com/i/web/status/123", "x.com/i/status/123#fragment"]
        code, rows, error, opener = run_check(links, fixture())
        self.assertEqual((code, len(rows), error), (0, 1, ""))
        row = rows[0]
        self.assertEqual(row["url"], URL)
        self.assertEqual(row["excerpt"], "A & B\nUnder review… article")
        self.assertTrue(row["possibly_truncated"])
        self.assertEqual(row["date"], "May 6, 2026")
        self.assertEqual(row["links"], ["https://t.co/source"])
        opener.open.assert_called_once()
        request = urlsplit(opener.open.call_args.args[0])
        self.assertEqual((request.scheme, request.netloc, request.path),
                         ("https", "publish.x.com", "/oembed"))
        self.assertEqual(parse_qs(request.query)["url"], ["https://x.com/i/status/123"])

    def test_invalid_batch_sends_nothing(self):
        for invalid in ("https://x.com.example.org/u/status/456", "http://localhost/",
                        "x.com/@other/status/2", "x.com/u/status/0", "x.com/u/status/bad",
                        "x.com/u/status/123/other", "x.com/a/status/１２３"):
            with self.subTest(invalid=invalid):
                code, rows, error, opener = run_check([URL, invalid])
                self.assertEqual((code, rows), (2, []))
                self.assertNotIn(invalid, error)
                opener.open.assert_not_called()
        for batch in ([], [f"x.com/a/status/{i}" for i in range(1, 12)]):
            code, _, _, opener = run_check(batch)
            self.assertEqual(code, 2)
            opener.open.assert_not_called()

    def test_wrong_input_handle_is_flagged_even_for_duplicate(self):
        code, rows, _, _ = run_check([URL, "x.com/not_author/status/123"], fixture())
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["handle_mismatch"], ["not_author"])
        self.assertEqual(rows[0]["url"], URL)

    def test_do_not_vouch_for_an_unrelated_or_incomplete_response(self):
        for payload in (fixture(url=URL + "4"), fixture(author_url="https://x.com/other"),
                        fixture(html="<p>No date</p>"), fixture(html=None),
                        io.BytesIO(b"malformed"), io.BytesIO(b"x" * 65537)):
            code, rows, error, _ = run_check([URL], payload)
            self.assertEqual((code, rows), (1, []))
            self.assertIn("123", error)

    def test_stop_on_access_limit_redirect_or_unknown_outcome(self):
        for error in [URLError("timeout")] + [
            HTTPError(URL, n, "test", {}, None) for n in (302, 401, 403, 429, 500)
        ]:
            code, rows, message, opener = run_check([URL, URL + "4"], error, fixture())
            self.assertEqual((code, rows), (1, []))
            self.assertTrue(message)
            opener.open.assert_called_once()

    def test_missing_post_does_not_hide_another_result(self):
        code, rows, error, _ = run_check([URL + "4", URL],
                                         HTTPError(URL, 404, "absent", {}, None), fixture())
        self.assertEqual((code, rows[0]["url"]), (1, URL))
        self.assertIn("404", error)


if __name__ == "__main__":
    unittest.main()
