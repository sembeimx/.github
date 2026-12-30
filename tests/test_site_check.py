"""The page checks a release runs against the deployed site (``release/check_site.py``).

A local HTTP server stands in for the site. The checks must pass on a site that serves its
pages and fail on every way a site can be broken while ``/health`` answers 200.
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

RELEASE_DIR = Path(__file__).resolve().parent.parent / 'release'

sys.path.insert(0, str(RELEASE_DIR))

import check_site

NOTES = [f'/blog/post/note-{number}' for number in range(1, 8)]
# A site with a blog: two listings that must link to a note, and notes sampled from the sitemap.
BLOG = ['--listing', '/', '--listing', '/blog', '--sample-prefix', '/blog/post/']
FAST = ['--wait', '5', '--pause', '0', *BLOG]


def _working_site() -> dict:
    """Path -> (status, body) of a site where every check passes. The sitemap lists seven notes."""
    listing = ''.join(f'<a href="{path}">note</a>' for path in NOTES[:3])
    # The sitemap names the public host, whatever host the checks are pointed at.
    locations = ''.join(f'<url><loc>https://example.test{path}</loc></url>' for path in ['/', '/blog', *NOTES])
    pages = {
        '/health': (200, '{"status": "ok"}'),
        '/': (200, f'<html><h1>Home</h1>{listing}</html>'),
        '/blog': (200, f'<html><h1>Blog</h1>{listing}</html>'),
        '/sitemap.xml': (200, f'<urlset>{locations}</urlset>'),
    }
    pages.update({path: (200, f'<html><h1>{path}</h1></html>') for path in NOTES})
    return pages


def test_a_site_that_serves_its_notes_passes(serve, capsys):
    base_url = serve(_working_site())

    assert check_site.main(['--base-url', base_url, *FAST]) == 0

    output = capsys.readouterr().out
    assert 'FAIL' not in output
    assert '7 of 7 checks passed' in output
    # /health, the two listings, the sitemap, and the first, middle and last note of the sitemap.
    passed = [line.split()[1].rstrip(':') for line in output.splitlines() if line.startswith('PASS ')]
    assert passed == ['/health', '/', '/blog', '/sitemap.xml', NOTES[0], NOTES[3], NOTES[6]]


def test_a_listing_that_answers_500_fails_the_run(serve, capsys):
    pages = _working_site()
    pages['/blog'] = (500, 'Internal Server Error')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 1

    output = capsys.readouterr().out
    assert 'FAIL /blog: expected 200, got 500' in output
    assert '6 of 7 checks passed' in output


@pytest.mark.parametrize('path', ['/', '/blog'])
def test_a_listing_without_notes_fails_the_run(serve, capsys, path):
    pages = _working_site()
    pages[path] = (200, '<html><h1>Home</h1></html>')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 1

    output = capsys.readouterr().out
    assert f'FAIL {path}: answered 200 but links to no page under /blog/post/' in output
    assert '6 of 7 checks passed' in output


def test_a_note_that_answers_500_fails_the_run(serve, capsys):
    pages = _working_site()
    pages[NOTES[3]] = (500, 'Internal Server Error')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 1

    output = capsys.readouterr().out
    assert f'FAIL {NOTES[3]}: expected 200, got 500' in output
    assert '6 of 7 checks passed' in output


def test_a_note_without_a_heading_fails_the_run(serve, capsys):
    pages = _working_site()
    pages[NOTES[6]] = (200, '<html><body></body></html>')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 1

    assert f'FAIL {NOTES[6]}: answered 200 but shows no heading' in capsys.readouterr().out


def test_a_sitemap_without_notes_fails_the_run(serve, capsys):
    pages = _working_site()
    pages['/sitemap.xml'] = (200, '<urlset><url><loc>https://example.test/</loc></url></urlset>')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 1

    output = capsys.readouterr().out
    assert 'FAIL /sitemap.xml: answered 200 but lists no page under /blog/post/' in output
    # With no note to request, the three note checks do not exist.
    assert '3 of 4 checks passed' in output


def test_a_site_that_is_never_healthy_fails_before_the_checks(serve, capsys):
    pages = _working_site()
    pages['/health'] = (503, 'database down')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, '--wait', '1', '--pause', '0', *BLOG]) == 1

    output = capsys.readouterr().out
    assert 'FAIL /health did not answer 200 within 1 seconds (last answer: 503)' in output
    assert 'PASS' not in output


def test_a_server_that_does_not_answer_fails_the_run(capsys):
    # Port 9 (discard) has no listener on the loopback interface of a test machine.
    assert check_site.main(['--base-url', 'http://127.0.0.1:9', '--wait', '1', '--pause', '0', *BLOG]) == 1

    assert 'FAIL /health did not answer 200 within 1 seconds (last answer: none)' in capsys.readouterr().out


def test_a_page_the_proxy_refuses_once_is_asked_again(serve, capsys):
    pages = _working_site()
    pages['/blog'] = [(502, 'Bad Gateway'), pages['/blog']]
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 0

    assert '7 of 7 checks passed' in capsys.readouterr().out


def test_a_page_the_proxy_keeps_refusing_fails_the_run(serve, capsys):
    pages = _working_site()
    pages['/blog'] = (502, 'Bad Gateway')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST, '--attempts', '2']) == 1

    assert 'FAIL /blog: expected 200, got 502' in capsys.readouterr().out


def test_a_refusal_whose_body_is_cut_short_is_asked_again(serve, capsys):
    pages = _working_site()
    # The proxy announces 1000 bytes and the connection ends after a few.
    pages['/blog'] = [(502, 'Bad Gat', 1000), pages['/blog']]
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 0

    assert '7 of 7 checks passed' in capsys.readouterr().out


def test_a_page_that_is_cut_short_is_asked_again(serve, capsys):
    pages = _working_site()
    pages['/'] = [(200, '<html><h1>Hom', 1000), pages['/']]
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 0

    assert '7 of 7 checks passed' in capsys.readouterr().out


def test_an_error_of_the_app_is_not_asked_again(serve, capsys):
    pages = _working_site()
    # The second answer would pass: a 500 must fail on the first one.
    pages['/'] = [(500, 'Internal Server Error'), pages['/']]
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 1

    assert 'FAIL /: expected 200, got 500' in capsys.readouterr().out


def test_the_number_of_notes_is_a_choice(serve, capsys):
    base_url = serve(_working_site())

    assert check_site.main(['--base-url', base_url, *FAST, '--samples', '1']) == 0

    output = capsys.readouterr().out
    assert '5 of 5 checks passed' in output
    assert f'PASS {NOTES[0]}:' in output


def test_a_note_with_an_accent_in_its_address_is_requested(serve, capsys):
    pages = _working_site()
    locations = ''.join(f'<url><loc>https://example.test{path}</loc></url>' for path in NOTES)
    pages['/sitemap.xml'] = (
        200,
        f'<urlset>{locations}<url><loc>https://example.test/blog/post/café</loc></url></urlset>',
    )
    pages['/blog/post/caf%C3%A9'] = (200, '<html><h1>Café</h1></html>')
    base_url = serve(pages)

    assert check_site.main(['--base-url', base_url, *FAST]) == 0

    output = capsys.readouterr().out
    assert 'PASS /blog/post/caf%C3%A9: 200' in output
    assert '7 of 7 checks passed' in output


def test_an_address_the_sitemap_already_encoded_is_not_encoded_again():
    sitemap = '<urlset><url><loc>https://example.test/blog/post/caf%C3%A9</loc></url></urlset>'

    assert check_site.sample_paths(sitemap, '/blog/post/') == ['/blog/post/caf%C3%A9']


def test_an_address_that_cannot_be_sent_counts_as_no_answer():
    assert check_site.fetch('http://127.0.0.1:9/café') == (0, '')


def test_the_notes_are_spread_over_the_sitemap():
    assert check_site.pick(NOTES, 3) == [NOTES[0], NOTES[3], NOTES[6]]
    assert check_site.pick(NOTES, 2) == [NOTES[0], NOTES[6]]
    assert check_site.pick(NOTES[:2], 3) == NOTES[:2]
    assert check_site.pick(NOTES, 0) == []


def test_the_sitemap_gives_each_note_once_and_nothing_else():
    sitemap = (
        '<urlset>'
        '<url><loc>https://example.test/</loc></url>'
        '<url><loc>https://example.test/blog</loc></url>'
        '<url><loc> https://example.test/blog/post/one </loc></url>'
        '<url><loc>https://example.test/blog/post/two</loc></url>'
        '<url><loc>https://example.test/blog/post/one</loc></url>'
        '<url><loc>https://example.test/blog/post/</loc></url>'
        '</urlset>'
    )

    assert check_site.sample_paths(sitemap, '/blog/post/') == ['/blog/post/one', '/blog/post/two']


# --- the pages are arguments ----------------------------------------------------------------

QUICK = ['--wait', '5', '--pause', '0']


def _checked(output: str) -> list[str]:
    return [line.split()[1].rstrip(':') for line in output.splitlines() if line.startswith(('PASS ', 'FAIL '))]


def test_without_named_pages_the_home_page_is_the_one_page_and_no_sitemap_is_read(serve, capsys):
    # Neither a listing nor a sitemap exists on this site.
    base_url = serve({'/health': (200, 'ok'), '/': (200, '<html></html>')})

    assert check_site.main(['--base-url', base_url, *QUICK]) == 0

    output = capsys.readouterr().out
    assert _checked(output) == ['/health', '/']
    assert '2 of 2 checks passed' in output


def test_every_named_page_must_answer_200_and_the_home_page_is_not_added(serve, capsys):
    base_url = serve({'/health': (200, 'ok'), '/about': (200, 'about'), '/contact': (500, 'boom')})

    assert check_site.main(['--base-url', base_url, *QUICK, '--page', '/about', '--page', '/contact']) == 1

    output = capsys.readouterr().out
    assert _checked(output) == ['/health', '/about', '/contact']
    assert 'FAIL /contact: expected 200, got 500' in output
    assert '2 of 3 checks passed' in output


def test_a_listing_without_a_sample_prefix_is_refused(capsys):
    with pytest.raises(SystemExit) as stop:
        check_site.main(['--base-url', 'http://127.0.0.1:9', '--listing', '/blog'])

    assert stop.value.code == 2
    captured = capsys.readouterr()
    assert '--listing needs --sample-prefix' in captured.err
    assert captured.out == ''


def test_a_sample_prefix_samples_the_sitemap_of_the_given_path(serve, capsys):
    base_url = serve(
        {
            '/health': (200, 'ok'),
            '/': (200, 'home'),
            '/map.xml': (200, '<urlset><url><loc>https://example.com/item/a</loc></url></urlset>'),
            '/item/a': (200, '<h1>A</h1>'),
        }
    )

    args = ['--base-url', base_url, *QUICK, '--sample-prefix', '/item/', '--sitemap-path', '/map.xml']
    assert check_site.main(args) == 0

    output = capsys.readouterr().out
    assert _checked(output) == ['/health', '/', '/map.xml', '/item/a']
    assert '4 of 4 checks passed' in output


def test_the_health_path_is_a_choice(serve, capsys):
    base_url = serve({'/status': (200, 'ok'), '/': (200, 'home')})

    assert check_site.main(['--base-url', base_url, *QUICK, '--health-path', '/status']) == 0

    assert _checked(capsys.readouterr().out) == ['/status', '/']


def test_the_wait_names_the_health_path_it_asked(serve, capsys):
    base_url = serve({'/status': (503, 'down')})

    assert check_site.main(['--base-url', base_url, '--wait', '1', '--health-path', '/status']) == 1

    assert 'FAIL /status did not answer 200 within 1 seconds (last answer: 503)' in capsys.readouterr().out


# --- checking the arguments only ------------------------------------------------------------


def test_valid_arguments_are_accepted_without_a_single_request(capsys):
    with socket.create_server(('127.0.0.1', 0)) as server:
        server.settimeout(0.2)
        base_url = f'http://127.0.0.1:{server.getsockname()[1]}'

        assert check_site.main(['--base-url', base_url, *FAST, '--arguments-only']) == 0

        # Nobody connected.
        with pytest.raises(TimeoutError):
            server.accept()
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize(
    ('arguments', 'error'),
    [
        (['--listing', '/blog'], '--listing needs --sample-prefix'),
        (['--samples', 'three'], "argument --samples: invalid int value: 'three'"),
    ],
)
def test_arguments_that_are_not_valid_are_refused_the_same_way(capsys, arguments, error):
    with pytest.raises(SystemExit) as stop:
        check_site.main(['--base-url', 'http://127.0.0.1:9', *arguments, '--arguments-only'])

    assert stop.value.code == 2
    assert error in capsys.readouterr().err


# --- paths given as arguments ---------------------------------------------------------------


def test_paths_given_as_arguments_are_sent_percent_encoded_and_shown_as_given(serve, capsys):
    base_url = serve(
        {
            '/salud%C3%B3': (200, 'ok'),
            '/caf%C3%A9': (200, 'page'),
            '/search?q=caf%C3%A9': (200, 'found'),
            '/men%C3%BA': (200, '<a href="/item/a">a</a>'),
            '/mapa%C3%B1.xml': (200, '<urlset><url><loc>https://example.com/item/a</loc></url></urlset>'),
            '/item/a': (200, '<h1>A</h1>'),
        }
    )
    args = ['--base-url', base_url, '--wait', '1', '--pause', '0', '--health-path', '/saludó']
    args += ['--page', '/café', '--page', '/search?q=café', '--listing', '/menú']
    args += ['--sample-prefix', '/item/', '--sitemap-path', '/mapañ.xml']

    assert check_site.main(args) == 0

    output = capsys.readouterr().out
    assert _checked(output) == ['/saludó', '/café', '/search?q=café', '/menú', '/mapañ.xml', '/item/a']
    assert '6 of 6 checks passed' in output


def test_a_path_given_already_encoded_is_requested_as_it_is(serve, capsys):
    base_url = serve({'/health': (200, 'ok'), '/caf%C3%A9': (200, 'page')})

    assert check_site.main(['--base-url', base_url, *QUICK, '--page', '/caf%C3%A9']) == 0

    assert 'PASS /caf%C3%A9: 200' in capsys.readouterr().out


# --- arguments that cannot work -------------------------------------------------------------


@pytest.mark.parametrize('mode', [[], ['--arguments-only']], ids=['run', 'arguments-only'])
@pytest.mark.parametrize(
    ('arguments', 'named'),
    [
        (['--page', 'about'], '--page'),
        (['--health-path', 'health'], '--health-path'),
        (['--listing', 'blog', '--sample-prefix', '/p/'], '--listing'),
        (['--sample-prefix', 'p/'], '--sample-prefix'),
        (['--sitemap-path', 'sitemap.xml', '--sample-prefix', '/p/'], '--sitemap-path'),
        (['--samples', '0'], '--samples'),
        (['--samples', '-1'], '--samples'),
        (['--base-url', 'example.com'], '--base-url'),
        (['--base-url', '127.0.0.1:{port}'], '--base-url'),
        (['--base-url', 'http://127.0.0.1:port'], '--base-url'),
        (['--base-url', 'http://127.0.0.1:0'], '--base-url'),
        (['--base-url', 'http://127.0.0.1:{port}/#top'], '--base-url'),
        (['--base-url', 'http://127.0.0.1:{port}/?a=b'], '--base-url'),
        (['--base-url', 'http://user:secret@127.0.0.1:{port}'], '--base-url'),
        (['--base-url', 'http://127.0.0.1:{port}\n'], '--base-url'),
        (['--health-path', '/health\n'], '--health-path'),
        (['--page', '/a#b'], '--page'),
        (['--page', '//a'], '--page'),
        (['--sample-prefix', '/p/ '], '--sample-prefix'),
        (['--sample-prefix', '//p/'], '--sample-prefix'),
    ],
)
def test_arguments_that_cannot_work_are_refused_without_a_request(monkeypatch, capsys, arguments, named, mode):
    monkeypatch.setattr(check_site, 'REQUEST_TIMEOUT', 0.2)
    with socket.create_server(('127.0.0.1', 0)) as server:
        server.settimeout(0.2)
        port = server.getsockname()[1]
        given = [argument.format(port=port) for argument in arguments]
        # A --base-url of the case comes last, so it is the one used.
        argv = ['--base-url', f'http://127.0.0.1:{port}', '--wait', '0', '--pause', '0', *given, *mode]

        with pytest.raises(SystemExit) as stop:
            check_site.main(argv)

        assert stop.value.code == 2
        assert named in capsys.readouterr().err.splitlines()[-1]
        with pytest.raises(TimeoutError):
            server.accept()


# --- a prefix with a letter that is sent encoded --------------------------------------------

SPELLINGS = ['/artículos/', '/art%C3%ADculos/', '/art%c3%adculos/']


@pytest.mark.parametrize('link', SPELLINGS)
@pytest.mark.parametrize('prefix', SPELLINGS)
def test_a_listing_matches_the_prefix_written_raw_or_encoded(serve, capsys, prefix, link):
    base_url = serve(
        {
            '/health': (200, 'ok'),
            '/list': (200, f'<a href="{link}a">a</a>'),
            '/sitemap.xml': (200, '<urlset><url><loc>https://example.com/art%C3%ADculos/a</loc></url></urlset>'),
            '/art%C3%ADculos/a': (200, '<h1>A</h1>'),
        }
    )

    args = ['--base-url', base_url, *QUICK, '--listing', '/list', '--sample-prefix', prefix]
    assert check_site.main(args) == 0

    assert '4 of 4 checks passed' in capsys.readouterr().out


@pytest.mark.parametrize('location', SPELLINGS)
@pytest.mark.parametrize('prefix', SPELLINGS)
def test_the_sitemap_matches_the_prefix_written_raw_or_encoded(prefix, location):
    sitemap = f'<urlset><url><loc>https://example.com{location}a</loc></url></urlset>'

    (path,) = check_site.sample_paths(sitemap, prefix)

    assert path.lower() == '/art%c3%adculos/a'


def test_an_ascii_prefix_is_still_matched_only_as_it_is_written(serve, capsys):
    base_url = serve(
        {
            '/health': (200, 'ok'),
            # A share link that carries an encoded address is not a link to a page under the prefix.
            '/list': (200, '<a href="https://example.com/share?u=%2Fblog%2Fpost%2Fa">share</a>'),
            '/sitemap.xml': (200, '<urlset><url><loc>https://example.com/blog/post/a</loc></url></urlset>'),
            '/blog/post/a': (200, '<h1>A</h1>'),
        }
    )

    args = ['--base-url', base_url, *QUICK, '--listing', '/list', '--sample-prefix', '/blog/post/']
    assert check_site.main(args) == 1

    assert 'FAIL /list: answered 200 but links to no page under /blog/post/' in capsys.readouterr().out
