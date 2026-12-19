import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import release_request
from release_request import decode_release_please_pr, next_platform_version


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (["fix(api): prevent stale session"], "1.0.2"),
        (["perf: reduce polling overhead", "feat(ui): add prompt"], "1.1.0"),
        (["feat!: remove legacy endpoint"], "2.0.0"),
        (["fix: tighten auth\n\nBREAKING CHANGE: access tokens are now required"], "2.0.0"),
        (["chore: refresh pinned actions", "fix: handle empty feed"], "1.0.2"),
    ],
)
def test_platform_bump_uses_conventional_commits_and_breaking_footers(messages, expected):
    commits = [{"message": message} for message in messages]
    assert next_platform_version("1.0.1", commits) == expected


def test_platform_bump_requires_a_releasable_commit():
    with pytest.raises(ValueError, match="no releasable Conventional Commits"):
        next_platform_version("1.0.1", [{"message": "docs: clarify setup"}])


def test_version_floor_rejects_platform_version_below_component_tag():
    with pytest.raises(ValueError, match=r"1\.0\.2.*agent-common.*1\.1\.0"):
        release_request.validate_version_floor(
            "1.0.2", {"agent-common": "1.1.0", "platform": "1.0.1"}
        )


def test_version_floor_allows_platform_version_above_all_component_versions():
    release_request.validate_version_floor(
        "1.1.1", {"agent-common": "1.1.0", "platform": "1.0.1"}
    )


def test_build_manifest_publishes_linux_overlay_artifact():
    sources = {name: "a" * 40 for name in release_request.REPOSITORIES}
    manifest = release_request.build_manifest("1.1.1", sources, "1.1.0")
    linux = next(item for item in manifest["components"] if item["id"] == "agent-linux")

    overlay = next(
        artifact
        for artifact in linux["record"]["artifacts"]
        if artifact["id"] == "linux-overlay-x86_64"
    )
    assert overlay["url"].endswith(
        "/v1.1.1/guardian-overlay-x86_64-unknown-linux-gnu.tar.gz"
    )
    assert overlay["checksum_url"].endswith(
        "/v1.1.1/guardian-overlay-x86_64-unknown-linux-gnu.tar.gz.sha256"
    )
    assert any(
        asset["name"] == "guardian-overlay-x86_64-unknown-linux-gnu.tar.gz"
        for asset in linux["expected_assets"]
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"number": 17, "headBranchName": "release-please--branches--main"},
        {"number": 17, "headRefName": "release-please--branches--main"},
    ],
)
def test_release_please_pr_output_normalizes_head_branch(payload):
    normalized = decode_release_please_pr(payload)
    assert normalized == {
        "number": 17,
        "headRefName": "release-please--branches--main",
    }


def test_release_please_pr_output_requires_branch_and_number():
    with pytest.raises(ValueError, match="number and head branch"):
        decode_release_please_pr({"headBranchName": "release-please--branches--main"})


@pytest.mark.parametrize("payload", ["", " \n\t"])
def test_empty_release_please_pr_output_reports_blocker(payload):
    with pytest.raises(ValueError, match="untagged merged release PRs") as error:
        decode_release_please_pr(payload)
    assert not isinstance(error.value, json.JSONDecodeError)


def test_malformed_release_please_pr_output_reports_invalid_json():
    with pytest.raises(ValueError, match="invalid pull request JSON"):
        decode_release_please_pr("not JSON")


@pytest.mark.parametrize("branch_key", ["headBranchName", "headRefName"])
def test_record_pr_cli_emits_normalized_workflow_outputs(
    monkeypatch, tmp_path, capsys, branch_key
):
    state = {"issue_number": 3}
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state))
    recorded = []
    monkeypatch.setenv("ISSUE_TOKEN", "issue-token")
    monkeypatch.setattr(
        release_request, "record_release_pr", lambda *args: recorded.append(args)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release_request.py", "record-pr", "--state", str(state_path),
            "--pr-json", json.dumps({
                "number": 17, branch_key: "release-please--branches--main",
            }),
        ],
    )

    assert release_request.main() == 0

    assert recorded == [(
        state,
        {"number": 17, "headRefName": "release-please--branches--main"},
        "issue-token",
    )]
    assert capsys.readouterr().out == (
        "number=17\nbranch=release-please--branches--main\n"
    )


def test_record_pr_cli_rejects_empty_output_before_recording(
    monkeypatch, tmp_path, capsys
):
    state_path = tmp_path / "state.json"
    state_path.write_text('{"issue_number": 3}')
    monkeypatch.setattr(
        release_request, "record_release_pr",
        lambda *args: pytest.fail("empty output must not be recorded"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release_request.py", "record-pr", "--state", str(state_path),
            "--pr-json", "",
        ],
    )

    with pytest.raises(ValueError, match="did not create or return a pull request"):
        release_request.main()

    assert capsys.readouterr().out == ""


def test_update_pr_body_cli_uses_write_token(monkeypatch, tmp_path):
    state_path = tmp_path / 'state.json'
    state_path.write_text(json.dumps({'release_pr_number': 2}))
    notes_path = tmp_path / 'release-notes.md'
    notes_path.write_text('Release notes')
    captured = {}

    def fake_update(pr_number, state, notes, token):
        captured['token'] = token

    monkeypatch.setattr(release_request, 'update_release_pr_body', fake_update)
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'release_request.py',
            'update-pr-body',
            '--state',
            str(state_path),
            '--notes',
            str(notes_path),
        ],
    )
    monkeypatch.setenv('ISSUE_TOKEN', 'issue-read-token')
    monkeypatch.setenv('SOURCE_TOKEN', 'notes-read-token')
    monkeypatch.setenv('GH_TOKEN', 'release-write-token')

    release_request.main()

    assert captured['token'] == 'release-write-token'


def test_release_pr_body_links_notes_without_embedding_them(monkeypatch, tmp_path):
    state = {
        "version": "1.0.2",
        "issue_url": "https://github.com/Guardian-Parental-Controls/versions/issues/9",
        "release_pr_branch": "release-please--branches--main",
    }
    notes_path = tmp_path / "notes.md"
    notes_path.write_text("A very long set of external release notes", encoding="utf-8")
    requests = []
    current = {"body": "Release Please generated changelog."}

    def fake_api_json(token, path, *, method="GET", body=None, **kwargs):
        nonlocal current
        requests.append((method, body))
        if method == "GET":
            return current
        current = body
        return {}

    monkeypatch.setattr(release_request, "api_json", fake_api_json)
    release_request.update_release_pr_body(17, state, notes_path, "token")
    release_request.update_release_pr_body(17, state, notes_path, "token")

    body = current["body"]
    assert "Release Please generated changelog." in body
    assert "release-notes/v1.0.2.md" in body
    assert "A very long set of external release notes" not in body
    assert body.count(release_request.PR_NOTES_MARKER) == 1


def test_reopened_completed_issue_closes_without_resuming(monkeypatch):
    issue = {
        "state": "open",
        "title": "[Release] Request coordinated release",
        "author_association": "MEMBER",
    }
    state = {"issue_number": 42, "release_complete": True, "version": "1.0.2"}
    closed = []
    close_kwargs = []
    monkeypatch.setattr(release_request, "api_json", lambda *args, **kwargs: issue)
    monkeypatch.setattr(release_request, "progress_comment", lambda *args: (11, state))
    monkeypatch.setattr(
        release_request,
        "release_please_pr",
        lambda *_: {"number": 73, "url": "https://example.test/pull/73"},
    )
    monkeypatch.setattr(
        release_request,
        "close_issue",
        lambda *args, **kwargs: (closed.append(args), close_kwargs.append(kwargs)),
    )
    monkeypatch.setattr(
        release_request,
        "save_progress",
        lambda *args, **kwargs: pytest.fail("completed request must not resume"),
    )

    result = release_request.inspect_issue(42, "issue-token", "source-token")

    assert result["continue"] is False
    assert result["reason"] == "completed release PR #73"
    assert len(closed) == 1
    assert close_kwargs[0]["state_reason"] == "completed"


def test_reopened_in_progress_issue_resumes_matching_release_pr(monkeypatch):
    issue = {
        "state": "open",
        "title": "[Release] Request coordinated release",
        "author_association": "MEMBER",
    }
    state = {
        "issue_number": 42,
        "release_complete": False,
        "release_pr_number": 73,
        "version": "1.0.2",
    }
    saved = []
    monkeypatch.setattr(release_request, "api_json", lambda *args, **kwargs: issue)
    monkeypatch.setattr(release_request, "progress_comment", lambda *args: (11, state))
    monkeypatch.setattr(
        release_request,
        "release_please_pr",
        lambda *_: {
            "number": 73,
            "title": "chore: release 1.0.2",
            "headRefName": "release-please--branches--main",
            "url": "https://example.test/pull/73",
        },
    )
    monkeypatch.setattr(
        release_request, "save_progress", lambda *args, **kwargs: saved.append(args)
    )

    result = release_request.inspect_issue(42, "issue-token", "source-token")

    assert result["continue"] is True
    assert result["state"]["release_pr_number"] == 73
    assert result["state"]["release_pr_branch"] == "release-please--branches--main"
    assert saved
