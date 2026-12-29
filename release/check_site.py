"""Request the pages a visitor opens on a deployed site and fail unless each one answers.

    python3 release/check_site.py --base-url https://example.com [--wait 90]
        [--page /about] [--listing /blog] [--sample-prefix /blog/post/] [--samples 3] [--arguments-only]

It waits until the health path (``--health-path``, ``/health``) answers 200, for at most
``--wait`` seconds, then requests:

- The health path.
- Each ``--page``. It must answer 200.
- Each ``--listing``. It must answer 200 and link to at least one page under ``--sample-prefix``,
  which it therefore needs.
- With ``--sample-prefix``: the sitemap (``--sitemap-path``, ``/sitemap.xml``), which must list at
  least one path under the prefix, and ``--samples`` of those paths, spread over it: the first, the
  last and the ones evenly between. Each must show a heading. Without it the sitemap is not
  requested.

With no ``--page`` and no ``--listing``, the home page ``/`` is the one page.

``--base-url`` starts with ``http://`` or ``https://``, every path starts with ``/`` and
``--samples`` is at least 1. A path given as an argument is sent percent-encoded, as the paths of
the sitemap are, and is reported as it was given. The sample prefix matches links and sitemap
addresses whether they, or the prefix itself, are written raw or percent-encoded. With ``--arguments-only`` the arguments are checked and nothing is
requested: the exit code is 0 when they are valid, 2 when they are not.

One line is printed per page, and the exit code is 0 only when every page answers 200 with what
it must show.

``/health`` alone is not enough: a health endpoint can answer 200 while the pages that read the
database answer 500. So the pages a visitor opens are requested too.

A page is asked again, up to ``--attempts`` times, only when nothing answers, the answer is cut
short, or the proxy answers for an app that is restarting (502, 503, 504). Any other answer is
final: a 500 is the app's own.

Standard library only, because it runs on the deploy runner, outside the image.
"""

from __future__ import annotations

import argparse
import http.client
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

HEALTH_PATH = '/health'
SITEMAP_PATH = '/sitemap.xml'
REQUEST_TIMEOUT = 20
RETRY_STATUSES = frozenset({0, 502, 503, 504})
USER_AGENT = 'site-check/1.0'
# What a path may hold as it is. Anything else, an accented letter for one, is sent
# percent-encoded. `%` stays, so a path the sitemap already encoded is not encoded again.
PATH_SAFE = "/%:@!$&'()*+,;=~"


def encoded(path: str) -> str:
    """A path given as an argument, ready to be requested. Its ``?`` still starts the query."""
    return quote(path, safe=PATH_SAFE + '?')


def shows_a_heading(body: str) -> bool:
    return '<h1' in body.lower()


def prefix_pattern(prefix: str) -> re.Pattern[str]:
    """What the sample prefix looks like in a page or a path, written raw or percent-encoded.

    Only a character that is sent encoded has a second spelling, its hex digits in either case.
    Everything else is matched as it is written.
    """
    parts = []
    for char in unquote(prefix):
        sent = quote(char, safe=PATH_SAFE.replace('%', ''))
        parts.append(re.escape(char) if sent == char else f'(?:{re.escape(char)}|(?i:{sent}))')
    return re.compile(''.join(parts))


def sample_paths(sitemap: str, prefix: str) -> list[str]:
    """Paths under ``prefix`` that a sitemap lists, in its order, each one once, ready to be requested."""
    start = prefix_pattern(prefix)
    locations = re.findall(r'<loc>\s*([^<\s]+)\s*</loc>', sitemap)
    paths = (quote(urlsplit(location).path, safe=PATH_SAFE) for location in locations)
    return list(dict.fromkeys(path for path in paths if start.match(path) and not start.fullmatch(path)))


def pick(paths: list[str], count: int) -> list[str]:
    """``count`` paths spread over the list: the first, the last and the ones evenly between."""
    if count >= len(paths):
        return list(paths)
    if count <= 1:
        return paths[: max(count, 0)]
    last = len(paths) - 1
    return [paths[round(position * last / (count - 1))] for position in range(count)]


@dataclass(frozen=True)
class Check:
    path: str
    shows: Callable[[str], bool] = lambda body: True
    missing: str = ''

    def problem(self, status: int, body: str) -> str | None:
        """Why this answer fails the check, or None when it passes."""
        if status != 200:
            return f'{self.path}: expected 200, got {status or "no answer"}'
        if not self.shows(body):
            return f'{self.path}: answered 200 but {self.missing}'
        return None


def fetch(url: str) -> tuple[int, str]:
    """Status and body of one GET. It never raises: status 0 means that no whole answer came."""
    try:
        # The URL is the --base-url of this run plus a path of this file or of the site's sitemap.
        request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})  # noqa: S310
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:  # noqa: S310
            return response.status, response.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as error:
        # The status is the answer. The body of an error only fills the report and may be cut short.
        try:
            return error.code, error.read().decode('utf-8', errors='replace')
        except (OSError, http.client.HTTPException):
            return error.code, ''
    except (OSError, http.client.HTTPException, ValueError):
        # Nothing answered, the answer was cut short, or the address cannot be sent at all.
        return 0, ''


def fetch_patiently(url: str, attempts: int, pause: float) -> tuple[int, str]:
    """``fetch``, asked again while nothing answers or the proxy answers for the app."""
    status, body = fetch(url)
    for _ in range(attempts - 1):
        if status not in RETRY_STATUSES:
            break
        time.sleep(pause)
        status, body = fetch(url)
    return status, body


def wait_until_healthy(url: str, seconds: float) -> int:
    """Poll the health address once a second. Returns the last status: 200 as soon as it is healthy."""
    deadline = time.monotonic() + seconds
    while True:
        status, _ = fetch(url)
        if status == 200 or time.monotonic() >= deadline:
            return status
        time.sleep(1)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Request the pages a visitor opens and check the answers.')
    parser.add_argument('--base-url', required=True, help='the site, e.g. https://example.com')
    parser.add_argument('--wait', type=float, default=90, help='seconds to wait for the health path to answer 200')
    parser.add_argument('--health-path', default=HEALTH_PATH, help='path that answers 200 when the app is up')
    parser.add_argument('--page', action='append', default=[], help='path that must answer 200 (repeatable)')
    parser.add_argument(
        '--listing', action='append', default=[], help='path that must also link to a sampled page (repeatable)'
    )
    parser.add_argument('--sample-prefix', help='sample the pages the sitemap lists under this path')
    parser.add_argument('--sitemap-path', default=SITEMAP_PATH, help='the sitemap, read with --sample-prefix')
    parser.add_argument('--samples', type=int, default=3, help='how many pages of the sitemap to request')
    parser.add_argument('--attempts', type=int, default=3, help='requests per page while the proxy refuses')
    parser.add_argument('--pause', type=float, default=3, help='seconds between two requests of one page')
    parser.add_argument('--arguments-only', action='store_true', help='check the arguments and request nothing')
    args = parser.parse_args(argv)
    problem = argument_problem(args)
    if problem:
        parser.error(problem)
    return args


def is_a_site_address(url: str) -> bool:
    """An http or https address of a site and nothing else: a host, a port if needed, a path if needed.

    A user, a query or a fragment would swallow the paths that are added to it, so every request
    would go to one page and pass.
    """
    if has_a_blank(url) or any(mark in url for mark in '?#@'):
        return False
    try:
        parts = urlsplit(url)
        scheme, host, port = parts.scheme, parts.hostname, parts.port
    except ValueError:
        return False
    return scheme in ('http', 'https') and bool(host) and port != 0


def has_a_blank(text: str) -> bool:
    return any(character.isspace() for character in text)


def path_problem(name: str, path: str) -> str | None:
    if not path.startswith('/') or path.startswith('//'):
        return f'{name} must start with one /, not {path!r}'
    if has_a_blank(path) or '#' in path:
        return f'{name} must hold no blank and no #, not {path!r}'
    return None


def argument_problem(args: argparse.Namespace) -> str | None:
    """Why these arguments could never pass on any site, or None."""
    if not is_a_site_address(args.base_url):
        return f'--base-url must be a plain http:// or https:// address of a site, not {args.base_url!r}'
    paths = [
        ('--health-path', args.health_path),
        *(('--page', path) for path in args.page),
        *(('--listing', path) for path in args.listing),
        ('--sample-prefix', args.sample_prefix),
        ('--sitemap-path', args.sitemap_path),
    ]
    for name, path in paths:
        problem = path_problem(name, path) if path is not None else None
        if problem:
            return problem
    if args.samples < 1:
        return f'--samples must be at least 1, not {args.samples}'
    if args.listing and not args.sample_prefix:
        return '--listing needs --sample-prefix'
    return None


def first_checks(args: argparse.Namespace) -> list[Check]:
    """The health path, the pages and the listings, in the order they are requested."""
    pages = args.page if args.page or args.listing else ['/']
    prefix = args.sample_prefix

    def links_a_sample(body: str) -> bool:
        return prefix_pattern(prefix).search(body) is not None

    listings = (Check(path, links_a_sample, f'links to no page under {prefix}') for path in args.listing)
    return [Check(args.health_path), *(Check(path) for path in pages), *listings]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.arguments_only:
        return 0
    base_url = args.base_url.rstrip('/')

    last = wait_until_healthy(base_url + encoded(args.health_path), args.wait)
    if last != 200:
        print(
            f'FAIL {args.health_path} did not answer 200 within {args.wait:g} seconds (last answer: {last or "none"})'
        )
        return 1

    results = []

    def run(check: Check) -> str:
        status, body = fetch_patiently(base_url + encoded(check.path), args.attempts, args.pause)
        problem = check.problem(status, body)
        print(f'FAIL {problem}' if problem else f'PASS {check.path}: {status}, {len(body)} characters')
        results.append(problem is None)
        return body

    for check in first_checks(args):
        run(check)
    prefix = args.sample_prefix
    if prefix:
        listed = Check(
            args.sitemap_path, lambda body: bool(sample_paths(body, prefix)), f'lists no page under {prefix}'
        )
        sitemap = run(listed)
        # The samples come from the sitemap just read. When it failed there are none to request,
        # and its own failure already fails the run.
        for path in pick(sample_paths(sitemap, prefix), args.samples):
            run(Check(path, shows_a_heading, 'shows no heading'))

    print(f'{sum(results)} of {len(results)} checks passed')
    return 0 if all(results) else 1


if __name__ == '__main__':
    sys.exit(main())
