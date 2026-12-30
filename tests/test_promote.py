"""One image per commit, released without a build.

``release/publish.sh`` (build), ``release/promote.sh`` (runner) and ``release/remote.sh`` (host)
run here with stand-ins for ``gcloud``, ``docker``, ``python3``, ``sudo`` and ``git``. The
stand-ins log every call and keep a tiny registry (tag -> digest) in a folder, so the tests can
prove what each script changes, in which order, and that a failed step sends the site back to the
image it had.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RELEASE_DIR = ROOT / 'release'

REPOSITORY = 'registry.test/project/repo/site'
TARGET = 'sha256:' + 'a' * 64
PREVIOUS = 'sha256:' + 'b' * 64

STAND_IN = r"""#!/usr/bin/env bash
# Stand-in for gcloud, docker, python3, sudo and git. It logs the call, answers from the files
# in $STAND_IN_STATE, and fails the n-th call of a kind when the file `fail` holds `<kind>:<n>`.
# With STAND_IN_READS_STDIN set, every call first reads all of its stdin, as a real
# `docker compose run` does.
set -u
name="$(basename "$0")"
state="$STAND_IN_STATE"

count() {
  local file="$state/count_$1" number
  number=$(( $(cat "$file" 2>/dev/null || echo 0) + 1 ))
  echo "$number" > "$file"
  echo "$number"
}
fail_if_told() { if grep -qx "$1:$2" "$state/fail" 2>/dev/null; then exit 1; fi; }

if [ "$name" = sudo ]; then echo "$2" >> "$state/sudo_users"; shift 2; exec "$@"; fi
if [ -n "${STAND_IN_READS_STDIN:-}" ]; then cat > /dev/null; fi
echo "$name $*" >> "$state/calls.log"

case "$name $*" in
  'gcloud artifacts docker images describe '*)
    tag="${5##*:}"
    if [ ! -f "$state/tags/$tag" ]; then echo "ERROR: image $5 not found" >&2; exit 1; fi
    cat "$state/tags/$tag" ;;
  'gcloud artifacts docker tags list '*)
    ls "$state/tags" ;;
  'gcloud compute ssh '*' --command true')
    fail_if_told reach "$(count reach)" ;;
  'gcloud compute ssh '*)
    number="$(count ssh)"
    cat > "$state/ssh_stdin_$number"
    fail_if_told ssh "$number" ;;
  'docker buildx imagetools create '*)
    number="$(count create)"
    fail_if_told create "$number"
    echo "${6##*@}" > "$state/tags/${5##*:}" ;;
  'python3 '*' --arguments-only')
    exec "$STAND_IN_PYTHON" "$@" ;;
  'python3 '*)
    fail_if_told check "$(count check)" ;;
  'docker image inspect '*)
    case "$3" in
      *@sha256:*) cat "$state/layers_release" ;;
      sha256:*) cat "$state/layers_running" ;;
      *) cat "$state/layers_pointer" ;;
    esac ;;
  'docker inspect '*) echo 'sha256:image-of-the-container' ;;
  'docker compose '*' ps -q '*) cat "$state/container" ;;
esac
if [ -n "${STAND_IN_FAILS_ON:-}" ] && [[ "$name $*" == *"$STAND_IN_FAILS_ON"* ]]; then exit 1; fi
exit 0
"""


def _stand_ins(tmp_path: Path, names: tuple[str, ...]) -> tuple[Path, Path]:
    """Put the stand-ins first on PATH. Returns (bin folder, state folder)."""
    bin_dir = tmp_path / 'bin'
    state = tmp_path / 'state'
    bin_dir.mkdir()
    (state / 'tags').mkdir(parents=True)
    for name in names:
        (bin_dir / name).write_text(STAND_IN)
        (bin_dir / name).chmod(0o755)
    return bin_dir, state


def _calls(state: Path) -> list[str]:
    log = state / 'calls.log'
    return log.read_text().splitlines() if log.exists() else []


# --- publish.sh -----------------------------------------------------------------------------

COMMIT = 'c' * 40
LISTING = f'gcloud artifacts docker tags list {REPOSITORY} --format value(tag.basename())'
PUSHED = [f'docker tag site:ci {REPOSITORY}:sha-{COMMIT}', f'docker push {REPOSITORY}:sha-{COMMIT}']


class Registry:
    """A registry with its tags, and publish.sh asked to publish the image of COMMIT."""

    def __init__(self, tmp_path: Path):
        self.bin_dir, self.state = _stand_ins(tmp_path, ('gcloud', 'docker'))

    def holds(self, tag: str) -> None:
        (self.state / 'tags' / tag).write_text(TARGET + '\n')

    def run(self, fails_on: str = '') -> tuple[int, str, list[str]]:
        """Run publish.sh. Returns (exit code, output, calls)."""
        env = {
            **os.environ,
            'PATH': f'{self.bin_dir}{os.pathsep}{os.environ["PATH"]}',
            'STAND_IN_STATE': str(self.state),
            'STAND_IN_FAILS_ON': fails_on,
            'IMAGE_REPOSITORY': REPOSITORY,
        }
        result = subprocess.run(  # noqa: S603 - the script under test, with fixed arguments
            ['bash', str(RELEASE_DIR / 'publish.sh'), 'site:ci', COMMIT],  # noqa: S607
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return result.returncode, result.stdout + result.stderr, _calls(self.state)


@pytest.fixture
def registry(tmp_path):
    return Registry(tmp_path)


def test_the_image_of_a_new_commit_is_published_under_that_commit(registry):
    code, output, calls = registry.run()

    assert code == 0
    assert calls == [LISTING, *PUSHED]
    assert f'PUBLISHED {REPOSITORY}:sha-{COMMIT}' in output


def test_an_image_that_is_already_published_is_not_replaced(registry):
    registry.holds(f'sha-{COMMIT}')

    code, output, calls = registry.run()

    assert code == 0
    assert calls == [LISTING]
    assert f'{REPOSITORY}:sha-{COMMIT} is already published. It is not replaced.' in output


def test_the_image_of_another_commit_does_not_count_as_published(registry):
    registry.holds(f'sha-{COMMIT}0')
    registry.holds('production')

    code, _, calls = registry.run()

    assert code == 0
    assert calls == [LISTING, *PUSHED]


def test_a_registry_that_cannot_be_read_publishes_nothing(registry):
    code, output, calls = registry.run(fails_on='tags list')

    assert code == 1
    assert calls == [LISTING]
    assert 'Nothing was pushed.' in output


# --- promote.sh -----------------------------------------------------------------------------


def _step(call: str) -> str:
    """Which step of promote.sh a logged call belongs to."""
    if call.startswith('gcloud artifacts docker images describe '):
        return 'digest of ' + call.split()[5].rsplit(':', 1)[1]
    if call.startswith('docker buildx imagetools create '):
        return 'tag ' + call.split()[5].rsplit(':', 1)[1] + ' -> ' + call.split()[6].rsplit('@', 1)[1]
    if call.startswith('gcloud compute ssh '):
        return 'reach the host' if call.endswith(' --command true') else 'host'
    if call.startswith('python3 ') and 'check_site.py' in call:
        return 'check the settings' if call.endswith(' --arguments-only') else 'pages'
    return f'unexpected: {call}'


class Release:
    """A repository with one tagged commit, a registry that holds its image, and promote.sh."""

    def __init__(self, tmp_path: Path):
        self.bin_dir, self.state = _stand_ins(tmp_path, ('gcloud', 'docker', 'python3'))
        self.repo = tmp_path / 'repo'
        self.repo.mkdir()
        self.summary = tmp_path / 'summary.md'
        # No user or system git configuration: a signing rule there would break the commit.
        self.git_env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_SYSTEM': os.devnull}
        identity = ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid']
        self._git('init', '-q')
        self._git(*identity, 'commit', '-q', '--allow-empty', '-m', 'release')
        self._git(*identity, 'tag', '-a', 'v1.2.3', '-m', 'v1.2.3')
        self.commit = self._git('rev-parse', 'HEAD')
        self.set_tag(f'sha-{self.commit}', TARGET)
        self.set_tag('production', PREVIOUS)

    def _git(self, *arguments: str) -> str:
        result = subprocess.run(  # noqa: S603 - fixed git commands on a temporary repository
            ['git', *arguments],  # noqa: S607
            cwd=self.repo,
            env=self.git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def set_tag(self, tag: str, digest: str | None) -> None:
        path = self.state / 'tags' / tag
        if digest is None:
            path.unlink()
        else:
            path.write_text(digest + '\n')

    def tag(self, tag: str) -> str:
        return (self.state / 'tags' / tag).read_text().strip()

    def sent_to_host(self, number: int) -> str:
        """What the n-th SSH session received on stdin."""
        return (self.state / f'ssh_stdin_{number}').read_text()

    def run(self, ref: str = 'v1.2.3', fail: tuple[str, ...] = (), **settings: str) -> tuple[int, str, list[str]]:
        """Run promote.sh. Returns (exit code, output, steps)."""
        (self.state / 'fail').write_text(''.join(f'{entry}\n' for entry in fail))
        env = {
            **self.git_env,
            'PATH': f'{self.bin_dir}{os.pathsep}{os.environ["PATH"]}',
            'STAND_IN_STATE': str(self.state),
            'STAND_IN_PYTHON': sys.executable,
            'IMAGE_REPOSITORY': REPOSITORY,
            'VM_NAME': 'host-1',
            'VM_ZONE': 'zone-1',
            'GCP_PROJECT': 'project',
            'VM_PATH': '/srv/site',
            'SITE_URL': 'https://example.test',
            'GITHUB_STEP_SUMMARY': str(self.summary),
            **settings,
        }
        result = subprocess.run(  # noqa: S603 - the script under test, with fixed arguments
            ['bash', str(RELEASE_DIR / 'promote.sh'), ref],  # noqa: S607
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        # The settings check comes before everything and changes nothing: its own tests pin it.
        steps = [_step(call) for call in _calls(self.state)]
        return (
            result.returncode,
            result.stdout + result.stderr,
            [step for step in steps if step != 'check the settings'],
        )


def _page_checks(state: Path) -> list[str]:
    """The calls of the page check that request pages, without the check of the settings."""
    return [call for call in _calls(state) if call.startswith('python3 ') and not call.endswith(' --arguments-only')]


@pytest.fixture
def release(tmp_path):
    return Release(tmp_path)


def test_a_release_points_production_at_the_tested_image_and_checks_the_site(release):
    code, output, steps = release.run()

    assert code == 0
    assert steps == [
        f'digest of sha-{release.commit}',
        'digest of production',
        'reach the host',
        f'tag production -> {TARGET}',
        'host',
        'pages',
    ]
    assert release.tag('production') == TARGET
    sent = release.sent_to_host(1)
    assert f'EXPECT_DIGEST={TARGET}\n' in sent
    assert f'IMAGE_REPOSITORY={REPOSITORY}\n' in sent
    assert 'RUN_MIGRATIONS=true\n' in sent
    assert 'VM_PATH=/srv/site\n' in sent
    # The settings come first, then the host script itself.
    assert sent.index('EXPECT_DIGEST=') < sent.index((RELEASE_DIR / 'remote.sh').read_text())
    assert f'RELEASED v1.2.3 ({release.commit})' in output
    assert 'RELEASED' in release.summary.read_text()


def test_the_host_and_the_site_named_by_the_settings_are_the_ones_used(release):
    release.run()

    calls = _calls(release.state)
    sessions = [call for call in calls if call.startswith('gcloud compute ssh ')]
    session = 'gcloud compute ssh host-1 --zone zone-1 --project project --tunnel-through-iap --command'
    assert sessions == [f'{session} true', f'{session} bash -s']
    pages = _page_checks(release.state)[0]
    assert pages.endswith('check_site.py --base-url https://example.test --wait 90')


def test_a_commit_can_be_named_by_its_short_form(release):
    code, _, steps = release.run(ref=release.commit[:8])

    assert code == 0
    assert steps[0] == f'digest of sha-{release.commit}'


def test_a_ref_that_is_not_in_the_repository_changes_nothing(release):
    code, output, steps = release.run(ref='v9.9.9')

    assert code == 1
    assert steps == []
    assert "FAIL 'v9.9.9' is not a tag or commit of this repository. Nothing was changed." in output
    assert release.tag('production') == PREVIOUS


def test_a_commit_without_an_image_changes_nothing(release):
    release.set_tag(f'sha-{release.commit}', None)

    code, output, steps = release.run()

    assert code == 1
    assert steps == [f'digest of sha-{release.commit}']
    assert (
        f'FAIL the registry has no image for commit {release.commit} ({REPOSITORY}:sha-{release.commit}).'
        ' An image is published only for a commit that was the head of a push to the build branch'
        ' and passed its test. Nothing was changed.'
    ) in output
    assert 'Build image' not in output
    assert 'main' not in output
    assert release.tag('production') == PREVIOUS


def test_a_registry_answer_that_is_not_a_digest_changes_nothing(release):
    release.set_tag(f'sha-{release.commit}', 'latest')

    code, output, steps = release.run()

    assert code == 1
    assert steps == [f'digest of sha-{release.commit}']
    assert 'Nothing was changed.' in output
    assert release.tag('production') == PREVIOUS


def test_without_a_known_previous_image_nothing_is_changed(release):
    release.set_tag('production', None)

    code, output, steps = release.run()

    assert code == 1
    assert steps == [f'digest of sha-{release.commit}', 'digest of production']
    assert 'there would be nothing to go back to. Nothing was changed.' in output


def test_a_host_that_cannot_be_reached_changes_nothing(release):
    code, output, steps = release.run(fail=('reach:1',))

    assert code == 1
    assert steps == [f'digest of sha-{release.commit}', 'digest of production', 'reach the host']
    assert 'FAIL could not open a session on host-1. Nothing was changed.' in output
    assert release.tag('production') == PREVIOUS


def test_a_ref_is_never_read_as_an_option(release):
    code, output, steps = release.run(ref='--all')

    assert code == 1
    assert steps == []
    assert "FAIL '--all' is not a tag or commit of this repository. Nothing was changed." in output


def test_pages_that_fail_send_production_back_to_the_previous_image(release):
    code, output, steps = release.run(fail=('check:1',))

    assert code == 1
    assert steps[3:] == [
        f'tag production -> {TARGET}',
        'host',
        'pages',
        f'tag production -> {PREVIOUS}',
        'host',
        'pages',
    ]
    assert release.tag('production') == PREVIOUS
    back = release.sent_to_host(2)
    assert f'EXPECT_DIGEST={PREVIOUS}\n' in back
    # Going back never runs migrations, whatever the release was asked to do.
    assert 'RUN_MIGRATIONS=false\n' in back
    assert (
        f'FAILED v1.2.3 ({release.commit}) at the pages step: production is back on the previous image {PREVIOUS}'
        in output
    )
    assert 'Migrations are not undone' in output
    assert 'FAILED' in release.summary.read_text()


def test_a_release_updates_the_checkout_of_the_host_and_going_back_does_not(release):
    release.run(fail=('check:1',))

    assert 'UPDATE_CHECKOUT=true\n' in release.sent_to_host(1)
    # The way back does not depend on git: the checkout stays as the release left it.
    assert 'UPDATE_CHECKOUT=false\n' in release.sent_to_host(2)


def test_a_host_step_that_fails_sends_production_back_without_asking_the_pages(release):
    code, output, steps = release.run(fail=('ssh:1',))

    assert code == 1
    assert 'at the host step: production is back on the previous image' in output
    assert steps[3:] == [
        f'tag production -> {TARGET}',
        'host',
        f'tag production -> {PREVIOUS}',
        'host',
        'pages',
    ]
    assert release.tag('production') == PREVIOUS


def test_a_registry_tag_that_cannot_be_moved_leaves_the_host_alone(release):
    code, output, steps = release.run(fail=('create:1',))

    assert code == 1
    assert 'at the registry tag step: production is back on the previous image' in output
    # The host is only visited to confirm the previous image, never with the new one.
    assert steps[3:] == [f'tag production -> {TARGET}', f'tag production -> {PREVIOUS}', 'host', 'pages']
    assert f'EXPECT_DIGEST={PREVIOUS}\n' in release.sent_to_host(1)
    assert release.tag('production') == PREVIOUS


def test_when_going_back_fails_too_the_exit_code_says_so(release):
    code, output, _ = release.run(fail=('check:1', 'check:2'))

    assert code == 2
    assert f'FAILED v1.2.3 ({release.commit}) at the pages step, and going back to {PREVIOUS} failed too' in output
    assert 'The site needs attention now.' in output


def test_a_failed_release_of_the_image_already_in_production_has_nothing_to_go_back_to(release):
    release.set_tag('production', TARGET)

    code, output, steps = release.run(fail=('check:1',))

    # Nothing put production back, and nobody saw it working: that is not exit code 1.
    assert code == 2
    assert steps[3:] == [f'tag production -> {TARGET}', 'host', 'pages']
    assert 'that image was already the one in production, so there is nothing to go back to' in output
    assert 'The site needs attention now.' in output


def test_a_registry_step_that_fails_for_the_image_already_in_production_touches_nothing(release):
    release.set_tag('production', TARGET)

    code, output, steps = release.run(fail=('create:1',))

    assert code == 1
    assert steps[3:] == [f'tag production -> {TARGET}']
    assert 'that image was already the one in production and the host was not touched' in output


def test_a_rollback_is_the_same_script_without_migrations(release):
    code, output, steps = release.run(RUN_MIGRATIONS='false', PROMOTE_REASON='the listing answers 500')

    assert code == 0
    assert steps[3:] == [f'tag production -> {TARGET}', 'host', 'pages']
    assert 'RUN_MIGRATIONS=false\n' in release.sent_to_host(1)
    assert 'Migrations are not undone' not in output
    assert 'Reason: the listing answers 500' in release.summary.read_text()


def test_a_rollback_can_leave_the_checkout_of_the_host_alone(release):
    code, _, _ = release.run(RUN_MIGRATIONS='false', UPDATE_CHECKOUT='false')

    assert code == 0
    assert 'UPDATE_CHECKOUT=false\n' in release.sent_to_host(1)


def test_a_setting_with_spaces_reaches_the_host_as_one_value(release):
    release.run(VM_PATH='/srv/my site', MIGRATE_CMD='python nori.py migrate:upgrade')

    sent = release.sent_to_host(1)
    settings, _, _ = sent.partition('#!/usr/bin/env bash')
    printed = subprocess.run(  # noqa: S603 - evaluates the lines the script under test wrote
        ['bash', '-c', settings + 'printf "%s|%s" "$VM_PATH" "$MIGRATE_CMD"'],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    assert printed.stdout == '/srv/my site|python nori.py migrate:upgrade'


def test_a_missing_setting_stops_the_script_before_anything(release):
    code, output, steps = release.run(SITE_URL='')

    assert code != 0
    assert steps == []
    assert 'SITE_URL' in output


def test_the_page_settings_become_arguments_of_the_page_check_both_ways(release):
    release.run(
        fail=('check:1',),
        HEALTH_PATH='/status',
        SITE_PAGES='/about /contact?x=*',
        SITE_LISTINGS='/ /blog',
        SITE_SAMPLE_PREFIX='/blog/post/',
        SITE_SAMPLES='5',
    )

    checks = _page_checks(release.state)
    expected = (
        'check_site.py --base-url https://example.test --wait 90 --health-path /status'
        ' --page /about --page /contact?x=* --listing / --listing /blog --sample-prefix /blog/post/ --samples 5'
    )
    assert len(checks) == 2
    assert all(call.endswith(expected) for call in checks)


@pytest.mark.parametrize(('settings', 'user'), [({}, 'sembei'), ({'RUN_AS': 'deployer'}, 'deployer')])
def test_the_user_of_the_host_is_a_setting_sent_with_the_others(release, settings, user):
    code, _, _ = release.run(**settings)

    assert code == 0
    assert f'RUN_AS={user}\n' in release.sent_to_host(1)


def test_the_messages_name_the_tag_of_the_environment_and_not_production(release):
    release.set_tag('staging', PREVIOUS)

    code, output, _ = release.run(fail=('check:1', 'check:2'), POINTER_TAG='staging')

    assert code == 2
    assert 'The site needs attention now.' in output
    assert 'production' not in output.lower()
    assert 'production' not in release.summary.read_text().lower()


@pytest.mark.parametrize(
    'settings',
    [
        {'SITE_LISTINGS': '/blog'},
        {'SITE_SAMPLES': 'three'},
        {'SITE_PAGES': 'about'},
        {'HEALTH_PATH': 'health'},
        {'SITE_URL': 'example.test'},
    ],
)
def test_page_settings_that_are_not_valid_stop_the_release_before_anything(release, settings):
    # A git that logs its calls too: not even the ref is resolved.
    (release.bin_dir / 'git').write_text(STAND_IN)
    (release.bin_dir / 'git').chmod(0o755)

    code, output, steps = release.run(**settings)

    assert code == 1
    assert steps == []
    calls = _calls(release.state)
    assert len(calls) == 1
    assert calls[0].startswith('python3 ') and calls[0].endswith(' --arguments-only')
    message = (
        'FAIL the page check settings are not valid: check SITE_URL, SITE_WAIT, SITE_PAGES, SITE_LISTINGS,'
        ' SITE_SAMPLE_PREFIX, SITE_SAMPLES and HEALTH_PATH. Nothing was changed.'
    )
    assert message in output
    assert message in release.summary.read_text()
    assert release.tag('production') == PREVIOUS


def test_the_settings_that_were_checked_are_the_ones_the_page_check_receives(release):
    code, _, steps = release.run(SITE_LISTINGS='/blog', SITE_SAMPLE_PREFIX='/blog/post/', SITE_SAMPLES='2')

    assert code == 0
    assert steps[-1] == 'pages'
    first = _calls(release.state)[0]
    (pages,) = _page_checks(release.state)
    assert first == f'{pages} --arguments-only'


def test_a_page_setting_is_split_on_spaces_and_never_expanded(release):
    release.run(SITE_PAGES='/* /b')

    (pages,) = _page_checks(release.state)
    assert pages.endswith('check_site.py --base-url https://example.test --wait 90 --page /* --page /b')


@pytest.mark.parametrize(
    ('settings', 'arguments'),
    [
        ({'SITE_PAGES': '/a\n/b\n'}, '--page /a --page /b'),
        (
            {'SITE_LISTINGS': '/a\n/b\n', 'SITE_SAMPLE_PREFIX': '/p/'},
            '--listing /a --listing /b --sample-prefix /p/',
        ),
    ],
)
def test_a_page_setting_may_be_written_on_several_lines(release, settings, arguments):
    release.run(**settings)

    (pages,) = _page_checks(release.state)
    assert pages.endswith(f'--wait 90 {arguments}')


def test_a_user_with_shell_characters_reaches_the_host_as_one_value(release):
    release.run(RUN_AS='a b;c')

    settings, _, _ = release.sent_to_host(1).partition('#!/usr/bin/env bash')
    printed = subprocess.run(  # noqa: S603 - evaluates the lines the script under test wrote
        ['bash', '-c', settings + 'printf "%s" "$RUN_AS"'],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    assert printed.stdout == 'a b;c'


# --- remote.sh ------------------------------------------------------------------------------

LAYERS = '["sha256:layer-1","sha256:layer-2"]'
OTHER_LAYERS = '["sha256:layer-1","sha256:layer-9"]'


def _host_step(call: str) -> str:
    """Which step of remote.sh a logged call belongs to."""
    steps = {
        'git pull --ff-only': 'compose file',
        'docker image prune -f': 'prune',
        'docker compose -f compose.yml pull': 'pull',
        f'docker pull --quiet {REPOSITORY}@{TARGET}': 'pull the release',
        'docker compose -f compose.yml run --rm -T app python nori.py migrate:upgrade': 'migrations',
        'docker compose -f compose.yml up -d': 'restart',
        'docker compose -f compose.yml ps -q app': 'find the container',
        'docker compose -f compose.yml ps': 'state',
    }
    if call.startswith('docker image inspect ') or call.startswith('docker inspect '):
        return 'compare'
    return steps.get(call, f'unexpected: {call}')


class Host:
    """A host where the image of the release, the pulled tag and the container all agree."""

    def __init__(self, tmp_path: Path):
        self.bin_dir, self.state = _stand_ins(tmp_path, ('sudo', 'git', 'docker'))
        self.site = tmp_path / 'site'
        self.site.mkdir()
        for name in ('layers_release', 'layers_pointer', 'layers_running'):
            self.set(name, LAYERS)
        self.set('container', 'container-1')

    def set(self, name: str, value: str) -> None:
        (self.state / name).write_text(value + '\n' if value else '')

    def run(self, fails_on: str = '', **settings: str) -> tuple[int, str, list[str]]:
        """Run remote.sh the way promote.sh sends it. Returns (exit code, output, steps)."""
        values = {
            'IMAGE_REPOSITORY': REPOSITORY,
            'POINTER_TAG': 'production',
            'RUN_AS': 'sembei',
            'EXPECT_DIGEST': TARGET,
            'VM_PATH': str(self.site),
            'COMPOSE_FILE': 'compose.yml',
            'SERVICE': 'app',
            'RUN_MIGRATIONS': 'true',
            'UPDATE_CHECKOUT': 'true',
            'MIGRATE_CMD': "'python nori.py migrate:upgrade'",
            **settings,
        }
        script = ''.join(f'{name}={value}\n' for name, value in values.items())
        script += (RELEASE_DIR / 'remote.sh').read_text()
        env = {
            **os.environ,
            'PATH': f'{self.bin_dir}{os.pathsep}{os.environ["PATH"]}',
            'STAND_IN_STATE': str(self.state),
            'STAND_IN_FAILS_ON': fails_on,
            # The script arrives on stdin. A command that reads stdin must not get the script.
            'STAND_IN_READS_STDIN': '1',
        }
        result = subprocess.run(  # noqa: S603 - the script under test, sent on stdin
            ['bash', '-s'],  # noqa: S607
            input=script,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        steps = [_host_step(call) for call in _calls(self.state)]
        return result.returncode, result.stdout + result.stderr, [step for step in steps if step != 'compare']


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_the_host_pulls_migrates_and_restarts_in_that_order(host):
    code, output, steps = host.run()

    assert code == 0
    assert steps == [
        'compose file',
        'pull',
        'pull the release',
        'prune',
        'migrations',
        'restart',
        'find the container',
        'state',
    ]
    assert f'OK app runs the image of this release ({TARGET})' in output


def test_a_command_that_reads_stdin_does_not_swallow_the_rest_of_the_script(host):
    # Here every command reads all of its stdin, as `docker compose run` does. If one of them
    # got the script, bash would find nothing left to run and end with exit code 0.
    code, _, steps = host.run()

    assert code == 0
    assert steps[-4:] == ['migrations', 'restart', 'find the container', 'state']


def test_the_host_compares_the_pulled_tag_and_the_container_with_the_release(host):
    host.run()

    compared = [call for call in _calls(host.state) if 'inspect ' in call]
    assert compared == [
        f'docker image inspect {REPOSITORY}@{TARGET} --format {{{{json .RootFS.Layers}}}}',
        f'docker image inspect {REPOSITORY}:production --format {{{{json .RootFS.Layers}}}}',
        'docker inspect container-1 --format {{.Image}}',
        'docker image inspect sha256:image-of-the-container --format {{json .RootFS.Layers}}',
    ]


def test_a_tag_that_brought_another_image_stops_before_the_migrations(host):
    host.set('layers_pointer', OTHER_LAYERS)

    code, output, steps = host.run()

    assert code == 1
    assert steps == ['compose file', 'pull', 'pull the release']
    assert f'FAIL {REPOSITORY}:production did not bring the image of this release ({TARGET})' in output
    assert 'The container was not touched.' in output


def test_an_image_without_layers_to_compare_is_not_taken_as_a_match(host):
    for name in ('layers_release', 'layers_pointer', 'layers_running'):
        host.set(name, '')

    code, output, steps = host.run()

    assert code == 1
    assert steps == ['compose file', 'pull', 'pull the release']
    assert 'The container was not touched.' in output


def test_a_rollback_does_not_run_migrations(host):
    code, _, steps = host.run(RUN_MIGRATIONS='false')

    assert code == 0
    assert 'migrations' not in steps
    assert steps[-3:] == ['restart', 'find the container', 'state']


def test_going_back_does_not_depend_on_git(host):
    # The remote of the checkout does not answer, or the checkout has diverged.
    code, output, steps = host.run(RUN_MIGRATIONS='false', UPDATE_CHECKOUT='false', fails_on='git pull')

    assert code == 0
    assert steps == ['pull', 'pull the release', 'prune', 'restart', 'find the container', 'state']
    assert f'OK app runs the image of this release ({TARGET})' in output


def test_a_release_stops_when_the_checkout_cannot_be_updated(host):
    code, _, steps = host.run(fails_on='git pull')

    assert code != 0
    assert steps == ['compose file']


def test_unused_images_that_cannot_be_removed_do_not_stop_the_release(host):
    code, output, steps = host.run(fails_on='image prune')

    assert code == 0
    assert steps[-5:] == ['prune', 'migrations', 'restart', 'find the container', 'state']
    assert 'WARN unused images were not removed' in output


def test_a_migration_command_that_fails_stops_before_the_restart(host):
    code, _, steps = host.run(fails_on='migrate:upgrade')

    assert code != 0
    assert steps[-1] == 'migrations'


def test_a_release_image_that_cannot_be_pulled_stops_before_the_migrations(host):
    code, _, steps = host.run(fails_on='docker pull --quiet')

    assert code != 0
    assert steps[-1] == 'pull the release'


def test_a_container_that_runs_another_image_fails_the_host_step(host):
    host.set('layers_running', OTHER_LAYERS)

    code, output, steps = host.run()

    assert code == 1
    assert steps[-2:] == ['restart', 'find the container']
    assert f'FAIL the container of app does not run the image of this release ({TARGET})' in output


def test_a_service_without_a_container_fails_the_host_step(host):
    host.set('container', '')

    code, output, _ = host.run()

    assert code == 1
    assert 'FAIL app has no container after the restart' in output


def test_the_host_runs_every_command_as_the_given_user(host):
    code, _, _ = host.run(RUN_AS='deployer')

    assert code == 0
    users = (host.state / 'sudo_users').read_text().split()
    # git, every docker compose step, the pull, the prune and the inspections.
    assert len(users) >= 10
    assert set(users) == {'deployer'}
