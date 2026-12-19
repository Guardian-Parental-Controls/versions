#!/usr/bin/env python3
"""Resolve issue-driven release requests and prepare their Release Please PR."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from compile_feed import compile_feed, parse_version
from release_coordinator import OWNER, check_commit_and_ci, gh
from release_manifest import load_manifest, stage_records

ROOT = Path(__file__).resolve().parents[1]
REPOSITORIES = {
    "agent-common": "agent-common",
    "agent-linux": "agent-linux",
    "agent-windows": "agent-windows",
    "agent-android": "agent-android",
    "platform": "platform",
    "docs": "docs",
    "translations": "translations",
}
COMPONENTS = tuple(REPOSITORIES)[:5]
STATE_MARKER = "<!-- guardian-release-state:"
PROGRESS_MARKER = "<!-- guardian-release-progress -->"
PR_NOTES_MARKER = "<!-- guardian-coordinated-release-notes -->"
SHA_RE = re.compile(r"^[a-f0-9]{40}$")
STABLE_TAG_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
CONVENTIONAL_RE = re.compile(r"^(?P<type>[a-z]+)(?:\([^\n)]+\))?(?P<breaking>!)?:\s+.+$")


def gh_with_token(
    token: str, *args: str, input_text: str | None = None, allow_not_found: bool = False
) -> str:
    result = subprocess.run(
        ["gh", *args], input=input_text, check=False, capture_output=True, text=True,
        env={**os.environ, "GH_TOKEN": token},
    )
    if result.returncode:
        if allow_not_found and "http 404" in result.stderr.lower():
            return ""
        raise RuntimeError(result.stderr.strip() or f"gh {' '.join(args)} failed")
    return result.stdout.strip()


def api_json(
    token: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    allow_not_found: bool = False,
) -> Any:
    args = ["api"]
    payload = None
    if method != "GET":
        args.extend(["--method", method, path, "--input", "-"])
        payload = json.dumps(body or {})
    else:
        args.append(path)
    output = gh_with_token(token, *args, input_text=payload, allow_not_found=allow_not_found)
    return json.loads(output) if output else None


def issue_comments(issue_number: int, token: str) -> list[dict[str, Any]]:
    return api_json(
        token,
        f"repos/{OWNER}/versions/issues/{issue_number}/comments?per_page=100",
    )


def decode_state_from_comment(body: str) -> dict[str, Any] | None:
    start = body.find(STATE_MARKER)
    if start < 0:
        return None
    start += len(STATE_MARKER)
    end = body.find("-->", start)
    if end < 0:
        raise ValueError("release progress comment has a malformed state marker")
    encoded = body[start:end].strip()
    return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))


def progress_comment(issue_number: int, token: str) -> tuple[int | None, dict[str, Any] | None]:
    for comment in issue_comments(issue_number, token):
        body = comment.get("body") or ""
        if PROGRESS_MARKER in body:
            return int(comment["id"]), decode_state_from_comment(body)
    return None, None


def save_progress(
    issue_number: int,
    token: str,
    state: dict[str, Any] | None,
    status: str,
    details: str = "",
) -> None:
    comment_id, _ = progress_comment(issue_number, token)
    state_marker = ""
    if state is not None:
        encoded = base64.urlsafe_b64encode(
            json.dumps(state, sort_keys=True, separators=(",", ":")).encode()
        ).decode().rstrip("=")
        state_marker = f"\n\n{STATE_MARKER}{encoded}-->"
    body = (
        f"{PROGRESS_MARKER}\n## Coordinated release request #{issue_number}\n\n"
        f"**Status:** {status}\n\n{details}{state_marker}"
    )
    if comment_id:
        api_json(
            token,
            f"repos/{OWNER}/versions/issues/comments/{comment_id}",
            method="PATCH",
            body={"body": body},
        )
    else:
        api_json(
            token,
            f"repos/{OWNER}/versions/issues/{issue_number}/comments",
            method="POST",
            body={"body": body},
        )


def authorize_request(issue: dict[str, Any], token: str) -> None:
    association = issue.get("author_association")
    if association in {"OWNER", "MEMBER"}:
        return
    username = issue.get("user", {}).get("login")
    if not username:
        raise PermissionError("release request has no issue author")
    permission = api_json(
        token,
        f"repos/{OWNER}/versions/collaborators/{username}/permission",
    )
    if permission.get("permission") not in {"write", "admin"}:
        raise PermissionError(
            "only organization members or repository maintainers may request a release"
        )


def release_please_pr(token: str) -> dict[str, Any] | None:
    output = gh_with_token(
        token,
        "pr", "list", "--repo", f"{OWNER}/versions", "--state", "open",
        "--limit", "100", "--json", "number,title,headRefName,headRefOid,body,labels,url",
    )
    prs = json.loads(output)
    for pr in prs:
        labels = {label["name"] for label in pr.get("labels", [])}
        if pr.get("headRefName", "").startswith("release-please--branches--main") or (
            "autorelease: pending" in labels
        ):
            return pr
    return None


def close_issue(
    issue_number: int,
    issue_token: str,
    reason: str,
    state_reason: str = "not_planned",
) -> None:
    api_json(
        issue_token,
        f"repos/{OWNER}/versions/issues/{issue_number}/comments",
        method="POST",
        body={"body": reason},
    )
    api_json(
        issue_token,
        f"repos/{OWNER}/versions/issues/{issue_number}",
        method="PATCH",
        body={"state": "closed", "state_reason": state_reason},
    )


def latest_ref(repo: str, token: str) -> str:
    repository = api_json(token, f"repos/{OWNER}/{repo}")
    branch = repository.get("default_branch")
    if not branch:
        raise ValueError(f"{repo}: repository has no default branch")
    commit = api_json(token, f"repos/{OWNER}/{repo}/commits/{branch}")
    sha = commit.get("sha")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise ValueError(f"{repo}: default branch did not resolve to a full commit SHA")
    return sha


def compare_commits(repo: str, base: str, head: str, token: str) -> list[dict[str, str]]:
    if not SHA_RE.fullmatch(base) or not SHA_RE.fullmatch(head):
        raise ValueError(f"{repo}: comparison refs must be full commit SHAs")
    if base == head:
        return []
    comparison = api_json(token, f"repos/{OWNER}/{repo}/compare/{base}...{head}?per_page=100")
    commits = comparison.get("commits", [])
    if int(comparison.get("total_commits", len(commits))) != len(commits):
        raise ValueError(f"{repo}: comparison exceeds the API's 100-commit page; refusing partial notes")
    if comparison.get("status") == "ahead" or comparison.get("status") == "identical":
        return [
            {
                "sha": commit["sha"],
                "url": commit.get("html_url", ""),
                "message": commit.get("commit", {}).get("message", ""),
            }
            for commit in commits
        ]
    raise ValueError(f"{repo}: release baseline {base} is not an ancestor of pinned source {head}")


def next_platform_version(current: str, commits: list[dict[str, str]]) -> str:
    major, minor, patch = parse_version(current)
    bump = 0
    for commit in commits:
        message = commit["message"]
        subject, _, body = message.partition("\n")
        match = CONVENTIONAL_RE.match(subject)
        if not match:
            continue
        if match.group("breaking") or re.search(r"^BREAKING CHANGE:\s*", body, re.MULTILINE):
            bump = max(bump, 3)
        elif match.group("type") == "feat":
            bump = max(bump, 2)
        elif match.group("type") in {"fix", "perf", "revert"}:
            bump = max(bump, 1)
    if bump == 0:
        raise ValueError("platform has no releasable Conventional Commits since the last coordinated release")
    if bump == 3:
        return f"{major + 1}.0.0"
    if bump == 2:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def validate_version_floor(candidate: str, floors: dict[str, str]) -> None:
    candidate_version = parse_version(candidate)
    conflicts = [
        (component, floor)
        for component, floor in floors.items()
        if candidate_version <= parse_version(floor)
    ]
    if conflicts:
        component, floor = max(conflicts, key=lambda entry: parse_version(entry[1]))
        raise ValueError(
            f"platform-derived version {candidate} is not above {component} version floor "
            f"{floor}; resolve the component/platform version mismatch before releasing"
        )


def latest_stable_tag_version(repo: str, token: str) -> str | None:
    """Return the highest stable semantic version tag, fetching every API page."""
    output = gh_with_token(
        token,
        "api",
        "--paginate",
        "--slurp",
        f"repos/{OWNER}/{repo}/tags?per_page=100",
    )
    pages = json.loads(output)
    versions = [
        match.group(1)
        for page in pages
        for tag in page
        if (match := STABLE_TAG_RE.fullmatch(tag.get("name", "")))
    ]
    return max(versions, key=parse_version) if versions else None


def component_version_floors(token: str) -> dict[str, str]:
    floors: dict[str, str] = {}
    for component_id in COMPONENTS:
        record_path = ROOT / "components" / f"{component_id}.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        floors[component_id] = record["version"]
        latest_tag = latest_stable_tag_version(component_id, token)
        if latest_tag and parse_version(latest_tag) > parse_version(floors[component_id]):
            floors[component_id] = latest_tag
    return floors


def _asset_url(component_id: str, version: str, filename: str) -> str:
    return (
        f"https://github.com/{OWNER}/{component_id}/releases/download/v{version}/{filename}"
    )


def build_manifest(
    version: str,
    sources: dict[str, str],
    baseline_version: str,
) -> dict[str, Any]:
    components: list[dict[str, Any]] = []
    for component_id in COMPONENTS:
        old = json.loads((ROOT / "components" / f"{component_id}.json").read_text())
        record = json.loads(json.dumps(old))
        record["version"] = version
        expected: list[dict[str, str]] = []
        if component_id == "agent-common":
            record["artifacts"] = []
        elif component_id == "agent-linux":
            artifacts = []
            for arch in ("x86_64", "aarch64"):
                name = f"guardian-agent-{arch}-unknown-linux-gnu.tar.gz"
                checksum = f"{name}.sha256"
                expected.extend([{"name": name}, {"name": checksum, "checksum_for": name}])
                artifacts.append({
                    "id": f"linux-{arch}",
                    "url": _asset_url(component_id, version, name),
                    "checksum_url": _asset_url(component_id, version, checksum),
                })
            overlay_name = "guardian-overlay-x86_64-unknown-linux-gnu.tar.gz"
            overlay_checksum = f"{overlay_name}.sha256"
            expected.extend([
                {"name": overlay_name},
                {"name": overlay_checksum, "checksum_for": overlay_name},
            ])
            artifacts.append({
                "id": "linux-overlay-x86_64",
                "url": _asset_url(component_id, version, overlay_name),
                "checksum_url": _asset_url(component_id, version, overlay_checksum),
            })
            record["artifacts"] = artifacts
            record["install_script"] = re.sub(
                r"v[0-9]+\.[0-9]+\.[0-9]+", f"v{version}", record["install_script"]
            )
        elif component_id == "agent-windows":
            name = "guardian-agent-x86_64-pc-windows-msvc.msi"
            checksum = f"{name}.sha256"
            expected.extend([{"name": name}, {"name": checksum, "checksum_for": name}])
            record["artifacts"] = [{
                "id": "windows-x86_64",
                "url": _asset_url(component_id, version, name),
                "checksum_url": _asset_url(component_id, version, checksum),
            }]
        elif component_id == "agent-android":
            name = f"guardian-android-agent-v{version}.apk"
            signature = f"guardian-android-agent-v{version}.signature-checksum"
            expected.extend([{"name": name}, {"name": signature, "signature_for": name}])
            record["artifacts"] = [{
                "id": "android-apk",
                "url": _asset_url(component_id, version, name),
                "signature_checksum": "pending-candidate-verification",
            }]
        elif component_id == "platform":
            record["translations_revision"] = sources["translations"]
            record["artifacts"] = [{
                "id": "container",
                "url": f"ghcr.io/guardian-parental-controls/platform-server:v{version}",
            }]
        components.append({
            "id": component_id,
            "source_ref": sources[component_id],
            "tag": f"v{version}",
            "build": component_id != "agent-common",
            "expected_assets": expected,
            "record": record,
            **({"translations_ref": sources["translations"]} if component_id == "platform" else {}),
        })

    manifest = {"release_id": version, "version": version, "components": components}
    # Run the same strict validator used by the artifact promotion coordinator.
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json") as stream:
        json.dump(manifest, stream)
        stream.flush()
        return load_manifest(Path(stream.name))


def aggregate_notes(
    baselines: dict[str, str], sources: dict[str, str], token: str
) -> tuple[str, dict[str, list[dict[str, str]]]]:
    changes: dict[str, list[dict[str, str]]] = {}
    for repo in REPOSITORIES:
        commits = compare_commits(repo, baselines[repo], sources[repo], token)
        changes[repo] = commits
    lines = ["# Coordinated release changes", ""]
    for repo, commits in changes.items():
        lines.extend([f"## {repo}", ""])
        if commits:
            lines.extend(
                f"- [{commit['message'].splitlines()[0]}]({commit['url']}) (`{commit['sha'][:7]}`)"
                for commit in commits
            )
        else:
            lines.append("- No commits since the last coordinated release.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n", changes


def calculate_state(issue: dict[str, Any], source_token: str) -> dict[str, Any]:
    baselines = json.loads((ROOT / "release-baselines.json").read_text(encoding="utf-8"))
    sources = {repo: latest_ref(repo, source_token) for repo in REPOSITORIES}
    for repo, sha in sources.items():
        if not SHA_RE.fullmatch(sha):
            raise ValueError(f"{repo}: pinned source is not a full commit SHA")
        check_commit_and_ci(f"{OWNER}/{repo}", sha)
    platform_changes = compare_commits(
        "platform", baselines["repositories"]["platform"], sources["platform"], source_token
    )
    version = next_platform_version(baselines["version"], platform_changes)
    validate_version_floor(version, component_version_floors(source_token))
    manifest = build_manifest(version, sources, baselines["version"])
    next_baselines = {"version": version, "repositories": sources}
    return {
        "issue_number": issue["number"],
        "issue_url": issue["html_url"],
        "version": version,
        "release_run_id": f"{version}-issue-{issue['number']}",
        "sources": sources,
        "baseline_version": baselines["version"],
        "baselines": baselines["repositories"],
        "next_baselines": next_baselines,
        "manifest": manifest,
    }


def inspect_issue(issue_number: int, issue_token: str, source_token: str) -> dict[str, Any]:
    issue = api_json(issue_token, f"repos/{OWNER}/versions/issues/{issue_number}")
    if issue.get("state") != "open":
        return {"continue": False, "reason": "issue is not open"}
    if not (issue.get("title") or "").startswith("[Release]"):
        return {"continue": False, "reason": "not a release request template issue"}
    authorize_request(issue, issue_token)
    _, prior_state = progress_comment(issue_number, issue_token)
    active_pr = release_please_pr(issue_token)
    if active_pr:
        if prior_state and prior_state.get("release_complete"):
            close_issue(
                issue_number,
                issue_token,
                f"A Release Please pull request is already open: #{active_pr['number']} {active_pr['url']}. Closing this request without further action.",
                state_reason="completed",
            )
            return {"continue": False, "reason": f"completed release PR #{active_pr['number']}"}
        same_request = prior_state and (
            prior_state.get("release_pr_number") == active_pr["number"]
            or (
                prior_state.get("marker_sha")
                and active_pr.get("title", "").endswith(prior_state.get("version", ""))
            )
        )
        if same_request:
            prior_state["release_pr_number"] = active_pr["number"]
            prior_state["release_pr_branch"] = active_pr["headRefName"]
            save_progress(
                issue_number, issue_token, prior_state, "Release Please PR is being finalized",
                f"Target version: **{prior_state['version']}**. Continuing the existing PR.",
            )
            return {"continue": True, "state": prior_state}
        close_issue(
            issue_number,
            issue_token,
            f"A Release Please pull request is already open: #{active_pr['number']} {active_pr['url']}. Closing this request without starting another release.",
        )
        return {"continue": False, "reason": f"existing Release Please PR #{active_pr['number']}"}

    state = prior_state or calculate_state(issue, source_token)
    if prior_state and prior_state.get("issue_number") != issue_number:
        raise ValueError("stored release state belongs to a different issue")
    save_progress(
        issue_number,
        issue_token,
        state,
        "Release candidate initialized",
        f"Target version: **{state['version']}**. Source commits and change-note baselines are pinned in this comment for repeatable retries.",
    )
    return {"continue": True, "state": state}


def write_manifest(state: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state["manifest"], indent=2, sort_keys=True) + "\n", encoding="utf-8")


def update_progress_from_state(state: dict[str, Any], issue_token: str, status: str, details: str) -> None:
    save_progress(int(state["issue_number"]), issue_token, state, status, details)


def stage_pr_files(state: dict[str, Any], destination: Path) -> None:
    manifest = state["manifest"]
    components_dir = destination / "components"
    stage_records(manifest, components_dir)
    (destination / "release-baselines.json").write_text(
        json.dumps(state["next_baselines"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    notes_path = destination / "release-notes" / f"v{state['version']}.md"
    notes_path.parent.mkdir(parents=True, exist_ok=True)
    notes, _ = aggregate_notes(
        state["baselines"],
        state["sources"],
        os.environ.get("SOURCE_TOKEN") or os.environ.get("GH_TOKEN", ""),
    )
    notes_path.write_text(notes, encoding="utf-8")
    feed_path = destination / "feed.json"
    feed_path.write_text(
        json.dumps(compile_feed(components_dir), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def load_state(issue_number: int, token: str) -> dict[str, Any]:
    _, state = progress_comment(issue_number, token)
    if state is None:
        raise ValueError(f"issue #{issue_number} has no coordinated-release state")
    return state


def create_release_marker(state: dict[str, Any], token: str) -> str:
    """Create an idempotent Release-As receipt commit on versions/main."""
    if state.get("marker_sha"):
        return state["marker_sha"]

    issue_number = int(state["issue_number"])
    path = f"release-requests/issue-{issue_number}.json"
    existing = api_json(
        token,
        f"repos/{OWNER}/versions/contents/{path}?ref=main",
        allow_not_found=True,
    )
    receipt = {
        "issue": state["issue_url"],
        "version": state["version"],
        "sources": state["sources"],
    }
    if existing:
        content = base64.b64decode(existing["content"]).decode("utf-8")
        if json.loads(content) != receipt:
            raise ValueError(f"existing release receipt for issue #{issue_number} does not match")
        commits = api_json(
            token,
            f"repos/{OWNER}/versions/commits?path={path}&per_page=100",
        )
        for commit in commits:
            message = commit.get("commit", {}).get("message", "")
            if f"Release-Issue: {state['issue_url']}" in message:
                return commit["sha"]
        raise ValueError(f"release receipt exists but its marker commit was not found: {path}")

    ref = api_json(token, f"repos/{OWNER}/versions/git/ref/heads/main")
    parent_sha = ref["object"]["sha"]
    parent = api_json(token, f"repos/{OWNER}/versions/git/commits/{parent_sha}")
    blob = api_json(
        token,
        f"repos/{OWNER}/versions/git/blobs",
        method="POST",
        body={"content": json.dumps(receipt, indent=2, sort_keys=True) + "\n", "encoding": "utf-8"},
    )
    tree = api_json(
        token,
        f"repos/{OWNER}/versions/git/trees",
        method="POST",
        body={
            "base_tree": parent["tree"]["sha"],
            "tree": [{"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]}],
        },
    )
    message = (
        f"feat(release): coordinate v{state['version']}\n\n"
        f"Release-As: {state['version']}\n"
        f"Release-Issue: {state['issue_url']}"
    )
    commit = api_json(
        token,
        f"repos/{OWNER}/versions/git/commits",
        method="POST",
        body={"message": message, "tree": tree["sha"], "parents": [parent_sha]},
    )
    api_json(
        token,
        f"repos/{OWNER}/versions/git/refs/heads/main",
        method="PATCH",
        body={"sha": commit["sha"], "force": False},
    )
    return commit["sha"]


def decode_release_please_pr(value: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(value, str):
        if not value.strip():
            raise ValueError(
                "Release Please did not create or return a pull request. "
                "Check the Release Please step for untagged merged release PRs or other blockers."
            )
        try:
            pr = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError("Release Please returned invalid pull request JSON") from error
    else:
        pr = value
    if not isinstance(pr, dict) or not pr.get("number"):
        raise ValueError("Release Please did not return a pull request number and head branch")
    branch = pr.get("headBranchName") or pr.get("headRefName")
    if not isinstance(branch, str) or not branch:
        raise ValueError("Release Please did not return a pull request head branch")
    normalized = {key: value for key, value in pr.items() if key != "headBranchName"}
    return {**normalized, "number": int(pr["number"]), "headRefName": branch}


def record_release_pr(state: dict[str, Any], pr: dict[str, Any], issue_token: str) -> None:
    state["release_pr_number"] = int(pr["number"])
    state["release_pr_branch"] = pr.get("headBranchName") or pr.get("headRefName")
    if not state["release_pr_branch"]:
        raise ValueError("release PR is missing its head branch")
    save_progress(
        int(state["issue_number"]), issue_token, state, "Release Please PR created",
        f"Target version: **{state['version']}**. Finalizing PR #{pr['number']}.",
    )


def update_release_pr_body(pr_number: int, state: dict[str, Any], notes_path: Path, token: str) -> None:
    pull = api_json(token, f"repos/{OWNER}/versions/pulls/{pr_number}")
    body = pull.get("body") or ""
    section = (
        f"{PR_NOTES_MARKER}\n"
        f"## Coordinated release v{state['version']}\n\n"
        f"Release request: {state['issue_url']}\n\n"
        f"The complete cross-repository notes are in [`release-notes/v{state['version']}.md`]("
        f"https://github.com/{OWNER}/versions/blob/main"
        f"/release-notes/v{state['version']}.md).\n\n"
        "The PR also updates the release feed and advances the pinned source baselines.\n\n"
        "<!-- /guardian-coordinated-release-notes -->"
    )
    end_marker = "<!-- /guardian-coordinated-release-notes -->"
    start = body.find(PR_NOTES_MARKER)
    if start >= 0:
        end = body.find(end_marker, start)
        body = body[:start].rstrip() + ("\n\n" + body[end + len(end_marker):].lstrip() if end >= 0 else "")
    updated = f"{body.rstrip()}\n\n{section}".strip()
    api_json(
        token,
        f"repos/{OWNER}/versions/pulls/{pr_number}",
        method="PATCH",
        body={"body": updated},
    )


def close_successful_issue(issue_number: int, issue_token: str, pr_number: int) -> None:
    state = load_state(issue_number, issue_token)
    state["release_complete"] = True
    save_progress(
        issue_number,
        issue_token,
        state,
        "Release PR opened; request complete",
        f"Coordinated component releases are complete and Release Please PR #{pr_number} is open.",
    )
    close_issue(
        issue_number,
        issue_token,
        f"Release Please PR #{pr_number} is open. Closing this request.",
        state_reason="completed",
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    inspect = subparsers.add_parser("inspect")
    inspect.add_argument("--issue", required=True, type=int)
    inspect.add_argument("--output", type=Path, required=True)
    write_manifest_parser = subparsers.add_parser("write-manifest")
    write_manifest_parser.add_argument("--state", type=Path, required=True)
    write_manifest_parser.add_argument("--output", type=Path, required=True)
    progress = subparsers.add_parser("progress")
    progress.add_argument("--state", type=Path, required=True)
    progress.add_argument("--status", required=True)
    progress.add_argument("--details", default="")
    load = subparsers.add_parser("load-state")
    load.add_argument("--issue", required=True, type=int)
    load.add_argument("--output", type=Path, required=True)
    capture = subparsers.add_parser("capture-manifest")
    capture.add_argument("--issue", required=True, type=int)
    capture.add_argument("--manifest", type=Path, required=True)
    capture.add_argument("--status", required=True)
    capture.add_argument("--details", default="")
    marker = subparsers.add_parser("create-marker")
    marker.add_argument("--state", type=Path, required=True)
    record_pr = subparsers.add_parser("record-pr")
    record_pr.add_argument("--state", type=Path, required=True)
    record_pr.add_argument("--pr-json", required=True, help="Release Please PR JSON output")
    update_pr = subparsers.add_parser("update-pr-body")
    update_pr.add_argument("--state", type=Path, required=True)
    update_pr.add_argument("--notes", type=Path, required=True)
    close = subparsers.add_parser("close-issue")
    close.add_argument("--state", type=Path, required=True)
    close.add_argument("--pr-number", type=int, required=True)
    fail = subparsers.add_parser("fail")
    fail.add_argument("--issue", required=True, type=int)
    fail.add_argument("--details", required=True)
    stage = subparsers.add_parser("stage-pr-files")
    stage.add_argument("--state", type=Path, required=True)
    stage.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()

    gh_token = os.environ.get("GH_TOKEN", "")
    issue_token = os.environ.get("ISSUE_TOKEN") or gh_token
    source_token = os.environ.get("SOURCE_TOKEN") or gh_token
    if args.command == "inspect":
        result = inspect_issue(args.issue, issue_token, source_token)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
        if result["continue"]:
            encoded = base64.urlsafe_b64encode(
                json.dumps(result["state"], sort_keys=True, separators=(",", ":")).encode()
            ).decode().rstrip("=")
            print(
                f"continue=true\nversion={result['state']['version']}"
                f"\nrelease_run_id={result['state']['release_run_id']}\nstate={encoded}"
            )
        else:
            print(f"continue=false\nreason={result['reason']}")
    elif args.command == "write-manifest":
        write_manifest(json.loads(args.state.read_text()), args.output)
    elif args.command == "progress":
        state = json.loads(args.state.read_text())
        update_progress_from_state(state, issue_token, args.status, args.details)
    elif args.command == "load-state":
        state = load_state(args.issue, issue_token)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    elif args.command == "capture-manifest":
        state = load_state(args.issue, issue_token)
        state["manifest"] = json.loads(args.manifest.read_text(encoding="utf-8"))
        save_progress(args.issue, issue_token, state, args.status, args.details)
    elif args.command == "create-marker":
        state = json.loads(args.state.read_text(encoding="utf-8"))
        state["marker_sha"] = create_release_marker(state, source_token)
        update_progress_from_state(
            state, issue_token, "Release Please marker committed",
            f"Version: **{state['version']}**. Preparing the Release Please PR.",
        )
    elif args.command == "record-pr":
        state = json.loads(args.state.read_text(encoding="utf-8"))
        pr = decode_release_please_pr(args.pr_json)
        record_release_pr(state, pr, issue_token)
        print(f"number={pr['number']}\nbranch={pr['headRefName']}")
    elif args.command == "update-pr-body":
        state = json.loads(args.state.read_text(encoding="utf-8"))
        if not state.get("release_pr_number"):
            raise ValueError("release PR number has not been recorded")
        update_release_pr_body(
            int(state["release_pr_number"]), state, args.notes, gh_token
        )
    elif args.command == "close-issue":
        state = json.loads(args.state.read_text(encoding="utf-8"))
        close_successful_issue(int(state["issue_number"]), issue_token, args.pr_number)
    elif args.command == "fail":
        _, state = progress_comment(args.issue, issue_token)
        save_progress(
            args.issue,
            issue_token,
            state,
            "Release failed; issue left open",
            args.details[:3000],
        )
    elif args.command == "stage-pr-files":
        stage_pr_files(json.loads(args.state.read_text()), args.destination)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (PermissionError, RuntimeError, ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error
