import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))

import release_coordinator as coordinator


def test_resolve_lightweight_tag(monkeypatch):
    monkeypatch.setattr(
        coordinator,
        'gh',
        lambda *args, **kwargs: json.dumps({'object': {'type': 'commit', 'sha': 'a' * 40}}),
    )

    assert coordinator.resolve_tag_commit('org/repo', 'v1.2.3') == 'a' * 40


def test_resolve_nested_annotated_tags(monkeypatch):
    results = iter(
        [
            json.dumps({'object': {'type': 'tag', 'sha': 'b' * 40}}),
            json.dumps({'object': {'type': 'tag', 'sha': 'c' * 40}}),
            json.dumps({'object': {'type': 'commit', 'sha': 'a' * 40}}),
        ]
    )
    monkeypatch.setattr(coordinator, 'gh', lambda *args, **kwargs: next(results))

    assert coordinator.resolve_tag_commit('org/repo', 'v1.2.3') == 'a' * 40


def test_resolve_tag_rejects_non_commit_git_objects(monkeypatch):
    monkeypatch.setattr(
        coordinator,
        'gh',
        lambda *args, **kwargs: json.dumps({'object': {'type': 'tree', 'sha': 'a' * 40}}),
    )

    with pytest.raises(ValueError, match='unsupported Git object type'):
        coordinator.resolve_tag_commit('org/repo', 'v1.2.3')


def test_gh_allows_only_expected_missing_resource(monkeypatch):
    def missing_release(*args, **kwargs):
        return subprocess.CompletedProcess(args=args, returncode=1, stdout='', stderr='release not found')

    monkeypatch.setattr(coordinator.subprocess, 'run', missing_release)
    assert coordinator.gh('release', 'view', 'v1.2.3', allow_not_found=True) == ''

    def permission_error(*args, **kwargs):
        return subprocess.CompletedProcess(args=args, returncode=1, stdout='', stderr='HTTP 403: Forbidden')

    monkeypatch.setattr(coordinator.subprocess, 'run', permission_error)
    with pytest.raises(RuntimeError, match='HTTP 403'):
        coordinator.gh('api', 'repos/org/repo/releases', allow_not_found=True)


def test_commit_preflight_uses_latest_check_attempt(monkeypatch):
    sha = 'a' * 40
    checks = {
        'check_runs': [
            {
                'id': 10,
                'name': 'unit tests',
                'app': {'id': 1},
                'status': 'completed',
                'conclusion': 'failure',
                'started_at': '2026-01-01T00:00:00Z',
            },
            {
                'id': 11,
                'name': 'unit tests',
                'app': {'id': 1},
                'status': 'completed',
                'conclusion': 'success',
                'started_at': '2026-01-02T00:00:00Z',
            },
        ]
    }

    def fake_gh(*args, **kwargs):
        if args[1].endswith('/check-runs?per_page=100'):
            return json.dumps(checks)
        return json.dumps({'sha': sha})

    monkeypatch.setattr(coordinator, 'gh', fake_gh)
    coordinator.check_commit_and_ci('org/repo', sha)

    checks['check_runs'][1]['conclusion'] = 'failure'
    with pytest.raises(ValueError, match='CI is not green'):
        coordinator.check_commit_and_ci('org/repo', sha)


def test_commit_preflight_ignores_candidate_dispatch_checks_only(monkeypatch):
    sha = 'a' * 40
    checks = {
        'check_runs': [
            {
                'id': 10,
                'name': 'build',
                'check_suite': {'id': 100},
                'app': {'id': 1},
                'status': 'completed',
                'conclusion': 'failure',
                'started_at': '2026-01-02T00:00:00Z',
            },
            {
                'id': 11,
                'name': 'unit',
                'check_suite': {'id': 101},
                'app': {'id': 1},
                'status': 'completed',
                'conclusion': 'success',
                'started_at': '2026-01-01T00:00:00Z',
            },
        ]
    }
    workflow_runs = {
        'workflow_runs': [
            {'check_suite_id': 100, 'event': 'repository_dispatch'},
            {'check_suite_id': 101, 'event': 'push'},
        ]
    }

    def fake_gh(*args, **kwargs):
        endpoint = " ".join(args)
        if endpoint.endswith('/check-runs?per_page=100'):
            return json.dumps(checks)
        if '/actions/runs?' in endpoint:
            return json.dumps(workflow_runs)
        return json.dumps({'sha': sha})

    monkeypatch.setattr(coordinator, 'gh', fake_gh)
    coordinator.check_commit_and_ci('org/repo', sha)

    workflow_runs['workflow_runs'][1]['event'] = 'pull_request'
    coordinator.check_commit_and_ci('org/repo', sha)

    workflow_runs['workflow_runs'][1]['event'] = 'push'
    checks['check_runs'][1]['conclusion'] = 'failure'
    with pytest.raises(ValueError, match='CI is not green: unit'):
        coordinator.check_commit_and_ci('org/repo', sha)


def test_android_candidate_is_pinned_to_common_source_sha(monkeypatch):
    common_sha = 'a' * 40
    android_sha = 'b' * 40
    payloads = []
    monkeypatch.setattr(coordinator, 'is_published_release', lambda component: False)
    monkeypatch.setattr(coordinator, 'find_run', lambda *args: None)

    def capture_dispatch(*args, **kwargs):
        if any(str(arg).endswith('/dispatches') for arg in args):
            payloads.append(json.loads(kwargs['input_text']))
        return ''

    monkeypatch.setattr(coordinator, 'gh', capture_dispatch)
    coordinator.dispatch_builds(
        {
            'release_id': '1.1.0',
            'version': '1.1.0',
            'components': [
                {'id': 'agent-common', 'build': False, 'source_ref': common_sha},
                {
                    'id': 'agent-android', 'build': True, 'source_ref': android_sha,
                    'tag': 'v1.1.0', 'expected_assets': [],
                },
            ],
        },
        '1.1.0-123',
    )

    assert payloads[0]['client_payload']['agent_common_ref'] == common_sha


def test_find_run_ignores_successful_candidate_from_stale_source(monkeypatch):
    component = {
        'id': 'agent-linux',
        'repository': 'https://github.com/Guardian-Parental-Controls/agent-linux',
        'source_ref': 'b' * 40,
    }
    calls = []

    def fake_gh(*args, **kwargs):
        calls.append(args)
        return json.dumps([
            {
                'databaseId': 123,
                'status': 'completed',
                'conclusion': 'success',
                'displayTitle': 'Release candidate 1.0.2-issue-1',
                'headSha': 'a' * 40,
            }
        ])

    monkeypatch.setattr(coordinator, 'gh', fake_gh)

    assert coordinator.find_run(component, '1.0.2-issue-1') is None
    assert 'headSha' in calls[0][-1]


def test_ensure_source_tag_creates_missing_tag_at_pinned_commit(monkeypatch):
    sha = 'a' * 40
    resolved = iter([None, sha])
    calls = []
    monkeypatch.setattr(coordinator, 'resolve_tag_commit', lambda *args: next(resolved))
    monkeypatch.setattr(coordinator, 'gh', lambda *args, **kwargs: calls.append(args) or '')

    coordinator.ensure_source_tag({'id': 'agent-common', 'tag': 'v1.1.0', 'source_ref': sha})

    assert calls == [
        (
            'api', '--method', 'POST',
            'repos/Guardian-Parental-Controls/agent-common/git/refs',
            '-f', 'ref=refs/tags/v1.1.0', '-f', f'sha={sha}',
        )
    ]


def test_ensure_source_tag_refuses_to_move_existing_tag(monkeypatch):
    sha = 'a' * 40
    monkeypatch.setattr(coordinator, 'resolve_tag_commit', lambda *args: 'b' * 40)
    with pytest.raises(ValueError, match='points to'):
        coordinator.ensure_source_tag({'id': 'agent-common', 'tag': 'v1.1.0', 'source_ref': sha})


def test_prepare_ensures_source_tags_before_verifying_drafts(monkeypatch, tmp_path):
    calls = []
    components = [
        {'id': 'agent-linux', 'tag': 'v1.0.2', 'source_ref': 'a' * 40},
        {'id': 'platform', 'tag': 'v1.0.2', 'source_ref': 'b' * 40},
    ]
    manifest = {'components': components}
    monkeypatch.setattr(coordinator, 'check_feed_versions', lambda *args: calls.append('feed'))
    monkeypatch.setattr(coordinator, 'stage_candidate_releases', lambda *args: calls.append('stage'))
    monkeypatch.setattr(
        coordinator,
        'ensure_source_tag',
        lambda component: calls.append(f"tag:{component['id']}"),
    )
    monkeypatch.setattr(coordinator, 'verify_draft_releases', lambda *args: calls.append('verify'))
    monkeypatch.setattr(coordinator, 'stage_records', lambda *args: calls.append('records'))

    coordinator.prepare(manifest, tmp_path, '1.0.2-issue-1')

    assert calls == ['feed', 'stage', 'tag:agent-linux', 'tag:platform', 'verify', 'records']


def test_stage_candidates_cli_ensures_tags_after_staging(monkeypatch, tmp_path):
    manifest = {
        'components': [
            {'id': 'agent-linux'},
            {'id': 'platform'},
        ]
    }
    manifest_path = tmp_path / 'release.json'
    calls = []

    monkeypatch.setattr(
        sys,
        'argv',
        [
            'release_coordinator.py',
            str(manifest_path),
            '--action',
            'stage-candidates',
            '--release-run-id',
            'test-run',
        ],
    )
    monkeypatch.setattr(coordinator, 'load_manifest', lambda _path: manifest)
    monkeypatch.setattr(
        coordinator,
        'stage_candidate_releases',
        lambda _manifest, _run_id: calls.append('stage'),
    )
    monkeypatch.setattr(
        coordinator,
        'ensure_source_tag',
        lambda component: calls.append(f"tag:{component['id']}"),
    )

    coordinator.main()

    assert calls == ['stage', 'tag:agent-linux', 'tag:platform']
    assert manifest_path.exists()


def test_draft_release_is_created_from_successful_candidate_artifacts(monkeypatch):
    names = {'guardian-agent.msi', 'guardian-agent.msi.sha256'}
    component = {
        'id': 'agent-windows',
        'build': True,
        'tag': 'v1.1.0',
        'source_ref': 'a' * 40,
        'expected_assets': [{'name': name} for name in names],
    }
    calls = []
    monkeypatch.setattr(coordinator, 'is_published_release', lambda _: False)
    monkeypatch.setattr(coordinator, 'find_run', lambda *_: {
        'databaseId': 123, 'status': 'completed', 'conclusion': 'success'
    })
    monkeypatch.setattr(coordinator, 'resolve_tag_commit', lambda *_: None)

    def fake_gh(*args, **kwargs):
        calls.append(args)
        if args[:2] == ('run', 'download'):
            target = Path(args[args.index('--dir') + 1])
            artifact_dir = target / 'windows-x86_64'
            artifact_dir.mkdir()
            for name in names:
                (artifact_dir / name).write_text('candidate', encoding='utf-8')
        return ''

    monkeypatch.setattr(coordinator, 'gh', fake_gh)
    coordinator.stage_candidate_releases({'components': [component]}, '1.1.0-123')

    create = next(call for call in calls if call[:2] == ('release', 'create'))
    upload = next(call for call in calls if call[:2] == ('release', 'upload'))
    assert '--draft' in create
    assert '--target' in create
    assert {Path(arg).name for arg in upload if arg.endswith(('.msi', '.sha256'))} == names


def test_draft_release_requires_exact_candidate_assets(monkeypatch):
    component = {
        'id': 'agent-windows', 'build': True, 'tag': 'v1.1.0', 'source_ref': 'a' * 40,
        'expected_assets': [{'name': 'expected.msi'}],
    }
    monkeypatch.setattr(coordinator, 'is_published_release', lambda _: False)
    monkeypatch.setattr(coordinator, 'find_run', lambda *_: {
        'databaseId': 123, 'status': 'completed', 'conclusion': 'success'
    })
    monkeypatch.setattr(coordinator, 'resolve_tag_commit', lambda *_: None)

    def fake_gh(*args, **kwargs):
        if args[:2] == ('run', 'download'):
            target = Path(args[args.index('--dir') + 1])
            target.mkdir(parents=True, exist_ok=True)
            (target / 'unexpected.msi').write_text('bad', encoding='utf-8')
        return ''

    monkeypatch.setattr(coordinator, 'gh', fake_gh)
    with pytest.raises(ValueError, match='candidate artifact mismatch'):
        coordinator.stage_candidate_releases({'components': [component]}, '1.1.0-123')


def test_partial_draft_release_uploads_only_missing_candidate_assets(monkeypatch):
    sha = 'a' * 40
    names = {'guardian-agent.msi', 'guardian-agent.msi.sha256'}
    component = {
        'id': 'agent-windows', 'build': True, 'tag': 'v1.1.0', 'source_ref': sha,
        'expected_assets': [{'name': name} for name in names],
    }
    calls = []
    monkeypatch.setattr(coordinator, 'is_published_release', lambda _: False)
    monkeypatch.setattr(coordinator, 'find_run', lambda *_: {
        'databaseId': 123, 'status': 'completed', 'conclusion': 'success'
    })
    monkeypatch.setattr(coordinator, 'resolve_tag_commit', lambda *_: sha)

    def fake_gh(*args, **kwargs):
        calls.append(args)
        if args[:3] == ('release', 'view', 'v1.1.0'):
            return json.dumps({'isDraft': True, 'assets': [{'name': 'guardian-agent.msi'}]})
        if args[:2] == ('run', 'download'):
            target = Path(args[args.index('--dir') + 1]) / 'windows-x86_64'
            target.mkdir()
            for name in names:
                (target / name).write_text('candidate', encoding='utf-8')
        if args[:2] == ('release', 'download'):
            target = Path(args[args.index('--dir') + 1])
            (target / 'guardian-agent.msi').write_text('candidate', encoding='utf-8')
        return ''

    monkeypatch.setattr(coordinator, 'gh', fake_gh)
    coordinator.stage_candidate_releases({'components': [component]}, '1.1.0-123')

    assert not any(call[:2] == ('release', 'create') for call in calls)
    upload = next(call for call in calls if call[:2] == ('release', 'upload'))
    uploaded_names = {Path(arg).name for arg in upload if arg.endswith(('.msi', '.sha256'))}
    assert uploaded_names == {'guardian-agent.msi.sha256'}


def test_partial_draft_rejects_existing_asset_that_differs_from_candidate(monkeypatch):
    component = {
        'id': 'agent-windows', 'build': True, 'tag': 'v1.1.0', 'source_ref': 'a' * 40,
        'expected_assets': [{'name': 'guardian-agent.msi'}],
    }
    monkeypatch.setattr(coordinator, 'is_published_release', lambda _: False)
    monkeypatch.setattr(coordinator, 'find_run', lambda *_: {
        'databaseId': 123, 'status': 'completed', 'conclusion': 'success'
    })
    monkeypatch.setattr(coordinator, 'resolve_tag_commit', lambda *_: component['source_ref'])

    def fake_gh(*args, **kwargs):
        if args[:3] == ('release', 'view', 'v1.1.0'):
            return json.dumps({'isDraft': True, 'assets': [{'name': 'guardian-agent.msi'}]})
        if args[:2] == ('run', 'download'):
            target = Path(args[args.index('--dir') + 1]) / 'windows-x86_64'
            target.mkdir()
            (target / 'guardian-agent.msi').write_text('candidate', encoding='utf-8')
        if args[:2] == ('release', 'download'):
            target = Path(args[args.index('--dir') + 1])
            (target / 'guardian-agent.msi').write_text('different', encoding='utf-8')
        return ''

    monkeypatch.setattr(coordinator, 'gh', fake_gh)
    with pytest.raises(ValueError, match='differs from the successful candidate'):
        coordinator.stage_candidate_releases({'components': [component]}, '1.1.0-123')


def test_android_signature_sidecar_is_checked_independent_of_sha_checksums(monkeypatch):
    signature_name = 'guardian-android-agent-v1.1.0.signature-checksum'
    apk_name = 'guardian-android-agent-v1.1.0.apk'
    component = {
        'id': 'agent-android',
        'build': True,
        'tag': 'v1.1.0',
        'source_ref': 'a' * 40,
        'expected_assets': [
            {'name': signature_name, 'signature_for': apk_name},
            {'name': apk_name},
        ],
        'record': {
            'artifacts': [{
                'url': f'https://github.com/Guardian-Parental-Controls/agent-android/releases/download/v1.1.0/{apk_name}',
                'signature_checksum': 'expected-signature',
            }],
        },
    }
    def fake_gh(*args, **kwargs):
        if args[:2] == ('release', 'view'):
            return json.dumps({
                'tagName': 'v1.1.0',
                'isDraft': True,
                'assets': [{'name': apk_name}, {'name': signature_name}],
            })
        if args[:2] == ('release', 'download'):
            directory = Path(args[args.index('--dir') + 1])
            (directory / apk_name).write_bytes(b'apk')
            (directory / signature_name).write_text('different-signature', encoding='utf-8')
        return ''

    monkeypatch.setattr(coordinator, 'gh', fake_gh)
    monkeypatch.setattr(coordinator, 'resolve_tag_commit', lambda *_: component['source_ref'])
    with pytest.raises(ValueError, match='differs from the feed signature checksum'):
        coordinator.verify_draft_releases({'components': [component]})
