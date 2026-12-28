#!/usr/bin/env python3
"""Check a short list of public X links using the official oEmbed endpoint."""

import json
import re
import sys
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, build_opener


POST = re.compile(
    r"(?:https?://)?(?:(?:www|mobile|m)\.)?(?:x|twitter)\.com/"
    r"([a-z0-9_]{1,15}|i/web)/status(?:es)?/([1-9][0-9]{0,19})"
    r"(?:/(?:photo|video)/[1-9][0-9]*)?/?(?:[?#]\S*)?",
    re.ASCII | re.IGNORECASE,
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Embed(HTMLParser):
    """Keep the text of the post separate from the byline and date link."""

    def __init__(self):
        super().__init__()
        self.paragraph = False
        self.href = None
        self.text = []
        self.dates = {}
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "p":
            self.paragraph = True
        elif tag == "br" and self.paragraph:
            self.text.append("\n")
        elif tag == "a":
            self.href = dict(attrs).get("href") or ""
            if self.paragraph and self.href.startswith("https://"):
                self.links.append(self.href)

    def handle_endtag(self, tag):
        if tag == "p":
            self.paragraph = False
        elif tag == "a":
            self.href = None

    def handle_data(self, data):
        if self.paragraph:
            self.text.append(data)
        elif self.href and (match := POST.fullmatch(self.href)):
            self.dates[match[2]] = data.strip()


def collect(lines):
    posts = {}
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        match = POST.fullmatch(line.strip())
        if not match:
            raise ValueError(f"line {number} is not a public X status link")
        user, post_id = match.groups()
        names = posts.setdefault(post_id, set())
        if user.lower() not in ("i", "i/web"):
            names.add(user.lower())
        if len(posts) > 10:
            raise ValueError("choose at most ten distinct posts per check")
    if not posts:
        raise ValueError("supply one public X status URL per line on stdin")
    return posts


def lookup(post_id, names, opener):
    # Only the decimal ID leaves this machine. Never request a supplied URL.
    params = urlencode({"url": f"https://x.com/i/status/{post_id}",
                        "omit_script": "true", "dnt": "true"})
    with opener.open("https://publish.x.com/oembed?" + params, timeout=10) as response:
        payload = response.read(65537)
    if len(payload) > 65536:
        raise ValueError("oversized embed")
    result = json.loads(payload)
    if not isinstance(result, dict) or not isinstance(result.get("html"), str):
        raise ValueError("unrecognised embed")
    post = POST.fullmatch(str(result.get("url", "")))
    if not post or post[2] != post_id:
        raise ValueError("wrong or missing post ID")
    author = post[1]
    if author.lower() in ("i", "i/web") or not re.fullmatch(
        rf"https://(?:x|twitter)\.com/{re.escape(author)}/?",
        str(result.get("author_url", "")), re.IGNORECASE | re.ASCII,
    ):
        raise ValueError("missing or inconsistent author")
    embed = Embed()
    embed.feed(result["html"])
    embed.close()
    date = embed.dates.get(post_id)
    if not date:
        raise ValueError("no date linked to this post ID")
    text = "".join(embed.text).strip()
    return {
        "url": f"https://x.com/{author}/status/{post_id}",
        "handle_mismatch": sorted(names - {author.lower()}),
        "date": date, "excerpt": text, "links": list(dict.fromkeys(embed.links)),
        "possibly_truncated": not text or "…" in text or "..." in text,
    }


def main(lines, opener):
    try:
        posts = collect(lines)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    status = 0
    for post_id, names in posts.items():
        try:
            report = lookup(post_id, names, opener)
        except HTTPError as exc:
            print(f"{post_id}: unavailable (HTTP {exc.code})", file=sys.stderr)
            if exc.code not in (404, 410):
                return 1
            status = 1
        except (URLError, OSError, ValueError) as exc:
            print(f"{post_id}: could not check embed ({exc})", file=sys.stderr)
            return 1
        else:
            print(json.dumps(report, ensure_ascii=False))
            if report["handle_mismatch"]:
                status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.stdin, build_opener(NoRedirect())))
