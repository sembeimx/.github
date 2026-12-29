"""The two reusable workflows: what they build, in which order, and how inputs reach the scripts."""

from __future__ import annotations

import os
import subprocess

import pytest
import workflow_files

SECOND_CHECKOUT = {
    'repository': '${{ job.workflow_repository }}',
    'ref': '${{ job.workflow_sha }}',
    'path': '.platform',
    'persist-credentials': False,
}


def _job(name: str) -> dict:
    (job,) = workflow_files.load(name)['jobs'].values()
    return job


def _inputs(name: str) -> dict:
    return workflow_files.triggers(workflow_files.load(name))['workflow_call']['inputs']


def _index(job: dict, text: str) -> int:
    """Position of the one step whose action or command holds ``text``."""
    (found,) = [i for i, step in enumerate(job['steps']) if text in step.get('uses', '') + step.get('run', '')]
    return found


def _checkouts(job: dict) -> list[int]:
    return [i for i, step in enumerate(job['steps']) if step.get('uses', '').startswith('actions/checkout@')]


@pytest.mark.parametrize('name', ['build-image.yml', 'promote.yml'])
def test_both_are_reusable_workflows_with_an_identity_token_and_read_access(name):
    assert list(workflow_files.triggers(workflow_files.load(name))) == ['workflow_call']
    assert _job(name)['permissions'] == {'contents': 'read', 'id-token': 'write'}
    assert _job(name)['timeout-minutes'] == '${{ inputs.timeout_minutes }}'
    assert _inputs(name)['timeout_minutes']['default'] == 20


@pytest.mark.parametrize('name', ['build-image.yml', 'promote.yml'])
def test_no_input_is_written_into_a_command(name):
    assert all('${{' not in run for run in workflow_files.runs(_job(name)))


def test_promoting_builds_nothing():
    text = (workflow_files.WORKFLOWS / 'promote.yml').read_text()

    assert 'docker build' not in text
    assert 'build-push-action' not in text
    assert 'workflows/deploy.yml' not in text


@pytest.mark.parametrize('name', ['build-image.yml', 'promote.yml'])
def test_the_scripts_come_from_the_commit_of_this_repository_that_is_running(name):
    job = _job(name)
    checkouts = _checkouts(job)

    assert len(checkouts) == 2
    assert job['steps'][checkouts[1]]['with'] == SECOND_CHECKOUT


def test_the_platform_checkout_comes_after_the_build_so_it_is_not_in_the_build_context():
    job = _job('build-image.yml')

    assert _checkouts(job)[0] < _index(job, 'docker build') < _checkouts(job)[1]


def test_credentials_come_after_the_test_and_publishing_comes_last():
    job = _job('build-image.yml')
    order = [
        _index(job, 'docker build'),
        _index(job, '"$TEST_COMMAND" "$LOCAL_IMAGE"'),
        _checkouts(job)[1],
        _index(job, 'google-github-actions/auth@'),
        _index(job, 'gcloud auth configure-docker'),
        _index(job, '.platform/release/publish.sh'),
    ]

    assert order == sorted(order)
    assert order[-1] == len(job['steps']) - 1
    assert job['steps'][-1]['run'] == '.platform/release/publish.sh "$LOCAL_IMAGE" "$GITHUB_SHA"'
    # The test cannot be skipped.
    assert 'if' not in job['steps'][order[1]]
    assert job['env']['LOCAL_IMAGE'] == 'site:ci'
    assert job['steps'][order[1]]['env']['TEST_COMMAND'] == '${{ inputs.test_command }}'
    assert job['steps'][order[0]]['env'] == {'BUILD_CONTEXT': '${{ inputs.context }}'}
    assert job['steps'][order[-1]]['env'] == {'IMAGE_REPOSITORY': '${{ inputs.image_repository }}'}


def test_an_image_is_published_only_when_its_test_passed():
    job = _job('build-image.yml')
    test = _index(job, '"$TEST_COMMAND"')

    assert job['steps'][test]['run'] == '"$TEST_COMMAND" "$LOCAL_IMAGE"'
    for step in job['steps'][test:]:
        assert 'if' not in step
        assert 'continue-on-error' not in step
    assert 'continue-on-error' not in job


def test_an_image_is_built_only_from_the_named_branch():
    assert _job('build-image.yml')['if'] == "github.ref == format('refs/heads/{0}', inputs.branch)"
    assert _inputs('build-image.yml')['branch']['default'] == 'main'


def test_the_build_inputs_and_their_defaults():
    inputs = _inputs('build-image.yml')
    required = {name for name, spec in inputs.items() if spec.get('required')}

    assert required == {'image_repository', 'environment', 'service_account', 'workload_identity_provider'}
    assert {name: inputs[name]['default'] for name in ('context', 'test_command', 'mysql_image')} == {
        'context': '.',
        'test_command': 'tests/smoke/run.sh',
        'mysql_image': '',
    }
    assert _job('build-image.yml')['environment'] == '${{ inputs.environment }}'


def test_the_database_is_optional_and_the_test_is_told_where_it_is():
    job = _job('build-image.yml')
    mysql = job['services']['mysql']

    # An empty image name starts no service.
    assert mysql['image'] == '${{ inputs.mysql_image }}'
    assert mysql['ports'] == ['3306:3306']
    assert mysql['env']['MYSQL_DATABASE'] == '${{ inputs.mysql_database }}'
    assert mysql['env']['MYSQL_USER'] == '${{ inputs.mysql_user }}'
    assert mysql['env']['MYSQL_PASSWORD'] == '${{ inputs.mysql_password }}'
    assert mysql['env']['MYSQL_ROOT_PASSWORD'] == '${{ inputs.mysql_password }}'
    env = job['steps'][_index(job, '"$TEST_COMMAND"')]['env']
    assert {name: value for name, value in env.items() if name.startswith('SMOKE_')} == {
        'SMOKE_DB_HOST': '127.0.0.1',
        'SMOKE_DB_PORT': '3306',
        'SMOKE_DB_NAME': '${{ inputs.mysql_database }}',
        'SMOKE_DB_USER': '${{ inputs.mysql_user }}',
        'SMOKE_DB_PASSWORD': '${{ inputs.mysql_password }}',
    }


@pytest.mark.parametrize('name', ['build-image.yml', 'promote.yml'])
def test_docker_logs_in_to_the_host_of_the_image_repository(name, tmp_path):
    job = _job(name)
    step = job['steps'][_index(job, 'gcloud auth configure-docker')]
    gcloud = tmp_path / 'gcloud'
    gcloud.write_text('#!/bin/sh\necho "$@"\n')
    gcloud.chmod(0o755)
    env = {
        'PATH': f'{tmp_path}{os.pathsep}{os.environ["PATH"]}',
        'IMAGE_REPOSITORY': 'region-docker.example.com/project/repo/site',
    }

    result = subprocess.run(  # noqa: S603 - the command of the workflow step, with a stand-in gcloud
        ['bash', '-e', '-c', step['run']],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout == 'auth configure-docker region-docker.example.com --quiet\n'
    assert step['env'] == {'IMAGE_REPOSITORY': '${{ inputs.image_repository }}'}


def test_promotions_of_one_site_never_run_at_once_nor_with_the_deploy_workflow():
    concurrency = _job('promote.yml')['concurrency']

    assert concurrency == {
        'group': 'deploy-${{ inputs.project_name }}-${{ inputs.environment }}',
        'cancel-in-progress': False,
    }
    assert concurrency == _job('deploy.yml')['concurrency']


def test_the_promotion_runs_the_script_from_the_history_of_the_caller():
    job = _job('promote.yml')
    checkouts = _checkouts(job)
    promote = _index(job, 'release/promote.sh')

    assert job['steps'][checkouts[0]]['with'] == {'fetch-depth': 0}
    assert checkouts[1] < _index(job, 'google-github-actions/auth@') < _index(job, 'configure-docker') < promote
    assert job['steps'][promote]['run'] == '.platform/release/promote.sh "$PROMOTE_REF"'
    assert job['environment'] == '${{ inputs.environment }}'


def test_every_setting_of_the_script_is_an_input_passed_through_the_environment():
    job = _job('promote.yml')
    env = job['steps'][_index(job, 'release/promote.sh')]['env']
    settings = {
        'PROMOTE_REF': 'ref',
        'PROMOTE_REASON': 'reason',
        'IMAGE_REPOSITORY': 'image_repository',
        'GCP_PROJECT': 'gcp_project',
        'VM_NAME': 'vm_name',
        'VM_ZONE': 'vm_zone',
        'VM_PATH': 'vm_path',
        'SITE_URL': 'site_url',
        'COMPOSE_FILE': 'compose_file',
        'SERVICE': 'service',
        'RUN_AS': 'run_as',
        'RUN_MIGRATIONS': 'run_migrations',
        'UPDATE_CHECKOUT': 'update_checkout',
        'MIGRATE_CMD': 'migrate_command',
        'HEALTH_PATH': 'health_path',
        'SITE_PAGES': 'pages',
        'SITE_LISTINGS': 'listings',
        'SITE_SAMPLE_PREFIX': 'sample_prefix',
        'SITE_SAMPLES': 'samples',
    }
    expected = {name: f'${{{{ inputs.{value} }}}}' for name, value in settings.items()}
    # Without a pointer tag, the tag is named after the environment.
    expected['POINTER_TAG'] = '${{ inputs.pointer_tag || inputs.environment }}'

    assert env == expected


def test_the_promotion_inputs_and_their_defaults():
    inputs = _inputs('promote.yml')
    required = {name for name, spec in inputs.items() if spec.get('required')}
    deploy = _inputs('deploy.yml')

    assert required == {
        'ref',
        'project_name',
        'image_repository',
        'service_account',
        'workload_identity_provider',
        'vm_name',
        'vm_path',
        'site_url',
    }
    for name in ('gcp_project', 'vm_zone', 'migrate_command'):
        assert inputs[name]['default'] == deploy[name]['default']
    assert inputs['environment']['default'] == 'production'
    assert inputs['pointer_tag']['default'] == ''
    assert inputs['run_migrations']['default'] is True
    assert inputs['update_checkout']['default'] is True
    assert inputs['samples']['default'] == 3
