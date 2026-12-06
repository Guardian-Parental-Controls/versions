import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))

from release_manifest import load_manifest, stage_records


COMPONENT_IDS = [
    'agent-common',
    'agent-linux',
    'agent-windows',
    'agent-android',
    'platform',
]
SHA = 'a' * 40


def manifest():
    components = []
    for component_id in COMPONENT_IDS:
        build = component_id != 'agent-common'
        assets = []
        artifacts = []
        if component_id == 'agent-linux':
            for arch in ['x86_64', 'aarch64']:
                name = f'guardian-agent-{arch}-unknown-linux-gnu.tar.gz'
                checksum = f'{name}.sha256'
                assets.extend([
                    {'name': name},
                    {'name': checksum, 'checksum_for': name},
                ])
                artifacts.append({
                    'id': f'linux-{arch}',
                    'url': f'https://github.com/Guardian-Parental-Controls/agent-linux/releases/download/v1.1.0/{name}',
                    'checksum_url': f'https://github.com/Guardian-Parental-Controls/agent-linux/releases/download/v1.1.0/{checksum}',
                })
            name = 'guardian-overlay-x86_64-unknown-linux-gnu.tar.gz'
            checksum = f'{name}.sha256'
            assets.extend([
                {'name': name},
                {'name': checksum, 'checksum_for': name},
            ])
            artifacts.append({
                'id': 'linux-overlay-x86_64',
                'url': f'https://github.com/Guardian-Parental-Controls/agent-linux/releases/download/v1.1.0/{name}',
                'checksum_url': f'https://github.com/Guardian-Parental-Controls/agent-linux/releases/download/v1.1.0/{checksum}',
            })
        elif component_id == 'agent-windows':
            name = 'guardian-agent-x86_64-pc-windows-msvc.msi'
            checksum = f'{name}.sha256'
            assets = [{'name': name}, {'name': checksum, 'checksum_for': name}]
            artifacts = [{
                'id': 'windows-x86_64',
                'url': f'https://github.com/Guardian-Parental-Controls/agent-windows/releases/download/v1.1.0/{name}',
                'checksum_url': f'https://github.com/Guardian-Parental-Controls/agent-windows/releases/download/v1.1.0/{checksum}',
            }]
        elif component_id == 'agent-android':
            apk = 'guardian-android-agent-v1.1.0.apk'
            signature = 'guardian-android-agent-v1.1.0.signature-checksum'
            assets = [{'name': apk}, {'name': signature, 'signature_for': apk}]
            artifacts = [{
                'id': 'android-apk',
                'url': f'https://github.com/Guardian-Parental-Controls/agent-android/releases/download/v1.1.0/{apk}',
                'signature_checksum': 'a-valid-signature-checksum',
            }]
        elif component_id == 'platform':
            artifacts = [{
                'id': 'container',
                'url': 'ghcr.io/guardian-parental-controls/platform-server:v1.1.0',
            }]

        components.append({
            'id': component_id,
            'source_ref': SHA,
            'tag': 'v1.1.0',
            'build': build,
            'expected_assets': assets,
            'record': {
                'version': '1.1.0',
                'repository': f'https://github.com/Guardian-Parental-Controls/{component_id}',
                'artifacts': artifacts,
                **({'translations_revision': SHA} if component_id == 'platform' else {}),
            },
            **({'translations_ref': SHA} if component_id == 'platform' else {}),
        })
    return {'release_id': '1.1.0', 'version': '1.1.0', 'components': components}


def write_manifest(tmp_path, payload):
    path = tmp_path / 'release.json'
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path


def test_manifest_requires_complete_coordinated_release(tmp_path):
    payload = manifest()
    assert len(load_manifest(write_manifest(tmp_path, payload))['components']) == 5

    payload['components'].pop()
    with pytest.raises(ValueError, match='missing components'):
        load_manifest(write_manifest(tmp_path, payload))


def test_manifest_requires_full_commit_sha_and_matching_tag(tmp_path):
    payload = manifest()
    payload['components'][0]['source_ref'] = 'main'
    with pytest.raises(ValueError, match='full commit SHA'):
        load_manifest(write_manifest(tmp_path, payload))


def test_platform_feed_revision_must_match_pinned_translations(tmp_path):
    payload = manifest()
    platform = next(item for item in payload['components'] if item['id'] == 'platform')
    platform['record']['translations_revision'] = 'b' * 40
    with pytest.raises(ValueError, match='translations_revision must match'):
        load_manifest(write_manifest(tmp_path, payload))

    payload = manifest()
    platform = next(item for item in payload['components'] if item['id'] == 'platform')
    del platform['translations_ref']
    with pytest.raises(ValueError, match='translations_ref must be a full commit SHA'):
        load_manifest(write_manifest(tmp_path, payload))


def test_android_signature_checksum_must_be_nonempty(tmp_path):
    payload = manifest()
    android = next(item for item in payload['components'] if item['id'] == 'agent-android')
    android['record']['artifacts'][0]['signature_checksum'] = ' '
    with pytest.raises(ValueError, match='signature_checksum must be a non-empty string'):
        load_manifest(write_manifest(tmp_path, payload))


def test_manifest_requires_expected_assets_to_match_feed_urls(tmp_path):
    payload = manifest()
    payload['components'][1]['expected_assets'][1]['name'] = 'wrong.tar.gz.sha256'
    with pytest.raises(ValueError, match='matching checksum_for asset'):
        load_manifest(write_manifest(tmp_path, payload))

    payload = manifest()
    payload['components'][1]['record']['artifacts'][0]['url'] = payload[
        'components'
    ][1]['record']['artifacts'][0]['url'].replace('v1.1.0', 'v1.0.0')
    with pytest.raises(ValueError, match='release v1.1.0'):
        load_manifest(write_manifest(tmp_path, payload))

    payload = manifest()
    linux = next(item for item in payload['components'] if item['id'] == 'agent-linux')
    linux['record']['artifacts'][0]['checksum_url'] = linux['record']['artifacts'][0][
        'checksum_url'
    ].replace('.tar.gz.sha256', '.other.sha256')
    with pytest.raises(ValueError, match='matching checksum_for asset'):
        load_manifest(write_manifest(tmp_path, payload))

    payload = manifest()
    payload['components'][0]['tag'] = 'v1.0.0'
    with pytest.raises(ValueError, match='tag must be'):
        load_manifest(write_manifest(tmp_path, payload))


def test_stage_records_validates_all_before_writing(tmp_path):
    payload = manifest()
    components_dir = tmp_path / 'components'
    components_dir.mkdir()
    (components_dir / 'platform.json').write_text(
        json.dumps({
            'version': '2.0.0',
            'repository': 'https://github.com/Guardian-Parental-Controls/platform',
            'artifacts': [],
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='downgrade'):
        stage_records(payload, components_dir)
    assert not (components_dir / 'agent-common.json').exists()


def test_stage_records_updates_the_full_set(tmp_path):
    payload = manifest()
    components_dir = tmp_path / 'components'
    written = stage_records(payload, components_dir)
    assert len(written) == 5
    assert json.loads((components_dir / 'agent-linux.json').read_text())['version'] == '1.1.0'
