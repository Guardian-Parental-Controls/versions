#!/usr/bin/env python3
"""Coordinate candidate builds and publish a complete Guardian release set."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from release_manifest import check_feed_versions, load_manifest, stage_records

OWNER = "Guardian-Parental-Controls"
REPOSITORIES = {
    "agent-common": "agent-common",
    "agent-linux": "agent-linux",
    "agent-windows": "agent-windows",
    "agent-android": "agent-android",
    "platform": "platform",
}
BUILD_WORKFLOWS = {
    "agent-linux": "release.yml",
    "agent-windows": "release.yml",
    "agent-android": "release.yml",
    "platform": "server-image.yml",
}


def gh(
    *args: str,
    input_text: str | None = None,
    check: bool = True,
    allow_not_found: bool = False,
) -> str:
    result = subprocess.run(
        ["gh", *args],
        input=input_text,
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode:
        error = result.stderr.lower()
        if allow_not_found and ("http 404" in error or "release not found" in error):
            return ""
        raise RuntimeError(result.stderr.strip() or f"gh {' '.join(args)} failed")
    return result.stdout.strip()


def repository(component: dict[str, Any]) -> str:
    return f"{OWNER}/{REPOSITORIES[component['id']]}"


def check_source_ref(component: dict[str, Any]) -> None:
    repo = repository(component)
    ref = component["source_ref"]
    check_commit_and_ci(repo, ref)

    tag_object_sha = resolve_tag_commit(repo, component["tag"])
    if tag_object_sha is None:
        return
    if tag_object_sha != ref:
        raise ValueError(f"{repo}:{component['tag']} points to {tag_object_sha}, not {ref}")


def workflow_events_by_check_suite(payload: Any) -> dict[int, str]:
    """Index Actions workflow events by check-suite id, including paginated output."""
    pages = payload if isinstance(payload, list) else [payload]
    events: dict[int, str] = {}
    for page in pages:
        for workflow_run in page.get("workflow_runs", []):
            suite_id = workflow_run.get("check_suite_id")
            event = workflow_run.get("event")
            if suite_id is not None and isinstance(event, str):
                events[int(suite_id)] = event
    return events


def check_commit_and_ci(repo: str, ref: str) -> None:
    commit = json.loads(gh("api", f"repos/{repo}/commits/{ref}"))
    if commit.get("sha") != ref:
        raise ValueError(f"{repo}: source_ref did not resolve to the requested commit")

    checks = json.loads(gh("api", f"repos/{repo}/commits/{ref}/check-runs?per_page=100"))
    runs = checks.get("check_runs", [])
    if not runs:
        raise ValueError(f"{repo}@{ref}: no CI check runs found; refusing release")
    workflow_pages = json.loads(
        gh(
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/actions/runs?head_sha={ref}&per_page=100",
        )
    )
    workflow_events = workflow_events_by_check_suite(workflow_pages)
    runs = [
        run
        for run in runs
        if workflow_events.get(int((run.get("check_suite") or {}).get("id", -1)))
        != "repository_dispatch"
    ]
    if not runs:
        raise ValueError(f"{repo}@{ref}: no source CI check runs found; refusing release")
    latest_by_context: dict[tuple[str, str], tuple[str, int, dict[str, Any]]] = {}
    for run in runs:
        app = run.get("app") or {}
        key = (str(app.get("id", app.get("slug", "unknown"))), str(run.get("name", "unnamed check")))
        timestamp = run.get("started_at") or run.get("created_at") or ""
        previous = latest_by_context.get(key)
        if previous is None or (timestamp, int(run.get("id", 0))) > previous[:2]:
            latest_by_context[key] = (timestamp, int(run.get("id", 0)), run)
    failures = [
        run.get("name", "unnamed check")
        for _, _, run in latest_by_context.values()
        if run.get("status") != "completed"
        or run.get("conclusion") not in {"success", "neutral", "skipped"}
    ]
    if failures:
        raise ValueError(f"{repo}@{ref}: CI is not green: {', '.join(failures)}")


def resolve_tag_commit(repo: str, tag: str) -> str | None:
    tag_ref = gh(
        "api",
        f"repos/{repo}/git/ref/tags/{tag}",
        allow_not_found=True,
    )
    if not tag_ref:
        return None
    tag_object = json.loads(tag_ref)["object"]
    for _ in range(10):
        object_type = tag_object.get("type")
        object_sha = tag_object.get("sha")
        if not isinstance(object_sha, str):
            raise ValueError(f"{repo}:{tag} has a malformed Git object")
        if object_type == "commit":
            return object_sha
        if object_type != "tag":
            raise ValueError(f"{repo}:{tag} resolves to unsupported Git object type {object_type!r}")
        annotated = json.loads(gh("api", f"repos/{repo}/git/tags/{object_sha}"))
        tag_object = annotated.get("object", {})
    raise ValueError(f"{repo}:{tag} exceeds the maximum annotated-tag depth")


def dispatch_builds(manifest: dict[str, Any], release_run_id: str) -> None:
    for component in manifest["components"]:
        if not component["build"]:
            continue
        if component["id"] != "platform" and is_published_release(component):
            continue
        existing_run = find_run(component, release_run_id)
        if existing_run and (
            existing_run.get("status") != "completed"
            or existing_run.get("conclusion") == "success"
        ):
            continue
        payload = {
            "release_id": manifest["release_id"],
            "release_run_id": release_run_id,
            "version": manifest["version"],
            "source_ref": component["source_ref"],
            "tag": component["tag"],
        }
        if component["id"] in {"agent-linux", "agent-windows", "agent-android"}:
            common = next(entry for entry in manifest["components"] if entry["id"] == "agent-common")
            payload["agent_common_ref"] = common["source_ref"]
        if component.get("translations_ref"):
            payload["translations_ref"] = component["translations_ref"]
        body = json.dumps({"event_type": "release-candidate", "client_payload": payload})
        gh("api", "--method", "POST", f"repos/{repository(component)}/dispatches", "--input", "-", input_text=body)


def find_run(component: dict[str, Any], release_run_id: str) -> dict[str, Any] | None:
    repo = repository(component)
    workflow = BUILD_WORKFLOWS[component["id"]]
    output = gh(
        "run",
        "list",
        "--repo",
        repo,
        "--workflow",
        workflow,
        "--event",
        "repository_dispatch",
        "--limit",
        "30",
        "--json",
        "databaseId,status,conclusion,displayTitle,headSha",
    )
    runs = json.loads(output)
    expected_title = f"Release candidate {release_run_id}"
    if component["id"] == "platform":
        expected_title = f"Server image candidate {release_run_id}"
    return next(
        (
            run
            for run in runs
            if run.get("displayTitle") == expected_title
            and run.get("headSha") == component["source_ref"]
        ),
        None,
    )


def wait_for_builds(manifest: dict[str, Any], release_run_id: str, timeout_seconds: int) -> None:
    pending = {
        entry["id"]: entry
        for entry in manifest["components"]
        if entry["build"]
        and (entry["id"] == "platform" or not is_published_release(entry))
    }
    deadline = time.monotonic() + timeout_seconds
    while pending and time.monotonic() < deadline:
        for component_id, component in list(pending.items()):
            run = find_run(component, release_run_id)
            if not run:
                continue
            if run["status"] == "completed":
                if run.get("conclusion") != "success":
                    raise RuntimeError(
                        f"{component_id} candidate failed (run {run['databaseId']}, "
                        f"{run.get('conclusion')})"
                    )
                del pending[component_id]
        if pending:
            time.sleep(15)
    if pending:
        raise TimeoutError(f"timed out waiting for builds: {', '.join(sorted(pending))}")


def expected_asset_names(component: dict[str, Any]) -> set[str]:
    return {asset["name"] for asset in component["expected_assets"]}


def is_published_release(component: dict[str, Any]) -> bool:
    release = gh(
        "release",
        "view",
        component["tag"],
        "--repo",
        repository(component),
        "--json",
        "isDraft",
        allow_not_found=True,
    )
    return bool(release) and not json.loads(release).get("isDraft", True)


def stage_candidate_releases(manifest: dict[str, Any], release_run_id: str) -> None:
    """Create draft releases only after every candidate workflow has succeeded."""
    for component in manifest["components"]:
        if not component["build"] or component["id"] == "platform":
            continue
        if is_published_release(component):
            continue

        repo = repository(component)
        existing_release = gh(
            "release", "view", component["tag"], "--repo", repo,
            "--json", "isDraft,assets", allow_not_found=True,
        )
        current_assets = set()
        if existing_release:
            release_data = json.loads(existing_release)
            if not release_data.get("isDraft"):
                continue
            current_assets = {asset["name"] for asset in release_data.get("assets", [])}
            unexpected = current_assets - expected_asset_names(component)
            if unexpected:
                raise ValueError(f"{repo}: draft release has unexpected assets: {sorted(unexpected)}")

        run = find_run(component, release_run_id)
        if not run or run.get("status") != "completed" or run.get("conclusion") != "success":
            raise RuntimeError(f"{component['id']}: successful candidate run is required to stage release")

        tagged_sha = resolve_tag_commit(repo, component["tag"])
        if tagged_sha is not None and tagged_sha != component["source_ref"]:
            raise ValueError(
                f"{repo}:{component['tag']} points to {tagged_sha}, not {component['source_ref']}"
            )

        with tempfile.TemporaryDirectory() as directory:
            gh("run", "download", str(run["databaseId"]), "--repo", repo, "--dir", directory)
            files = [path for path in Path(directory).rglob("*") if path.is_file()]
            by_name = {path.name: path for path in files}
            expected = expected_asset_names(component)
            if len(by_name) != len(files) or set(by_name) != expected:
                raise ValueError(
                    f"{repo} candidate artifact mismatch; expected {sorted(expected)}, "
                    f"got {sorted(by_name)}"
                )
            for asset in component["expected_assets"]:
                signature_for = asset.get("signature_for")
                if signature_for:
                    signature = by_name[asset["name"]].read_text(encoding="utf-8").strip()
                    signed_artifact = next(
                        (
                            artifact
                            for artifact in component["record"]["artifacts"]
                            if urlparse(artifact["url"]).path.rsplit("/", 1)[-1] == signature_for
                        ),
                        None,
                    )
                    if not signature or not signed_artifact:
                        raise ValueError(f"{repo}:{asset['name']} has no matching signed artifact")
                    signed_artifact["signature_checksum"] = signature
            if current_assets:
                existing_dir = Path(directory) / "existing-release"
                existing_dir.mkdir()
                gh(
                    "release", "download", component["tag"], "--repo", repo,
                    "--dir", str(existing_dir),
                )
                existing_files = [path for path in existing_dir.rglob("*") if path.is_file()]
                existing_by_name = {path.name: path for path in existing_files}
                if len(existing_by_name) != len(existing_files) or set(existing_by_name) != current_assets:
                    raise ValueError(f"{repo}: could not download the exact staged draft assets")
                for name, existing_file in existing_by_name.items():
                    if hashlib.sha256(existing_file.read_bytes()).digest() != hashlib.sha256(
                        by_name[name].read_bytes()
                    ).digest():
                        raise ValueError(
                            f"{repo}:{name} differs from the successful candidate artifact"
                        )
            if not existing_release:
                gh(
                    "release", "create", component["tag"],
                    "--repo", repo,
                    "--draft",
                    "--title", component["tag"],
                    "--target", component["source_ref"],
                    "--notes", "Staged by the Guardian versions release coordinator.",
                )
            missing = expected - current_assets
            if missing:
                gh(
                    "release", "upload", component["tag"],
                    *(str(by_name[name]) for name in sorted(missing)),
                    "--repo", repo,
                )


def verify_draft_releases(manifest: dict[str, Any]) -> None:
    for component in manifest["components"]:
        if not component["build"] or component["id"] == "platform":
            continue
        repo = repository(component)
        release = json.loads(
            gh("release", "view", component["tag"], "--repo", repo, "--json", "isDraft,assets,tagName")
        )
        if release.get("tagName") != component["tag"]:
            raise ValueError(f"{repo}: staged release has the wrong tag")
        tagged_sha = resolve_tag_commit(repo, component["tag"])
        if tagged_sha != component["source_ref"]:
            raise ValueError(
                f"{repo}:{component['tag']} points to {tagged_sha}, not {component['source_ref']}"
            )
        actual = {asset["name"] for asset in release.get("assets", [])}
        expected = expected_asset_names(component)
        if actual != expected:
            raise ValueError(
                f"{repo}:{component['tag']} asset mismatch; expected {sorted(expected)}, got {sorted(actual)}"
            )

        with tempfile.TemporaryDirectory() as directory:
            gh("release", "download", component["tag"], "--repo", repo, "--dir", directory)
            for asset in component["expected_assets"]:
                checksum_for = asset.get("checksum_for")
                if checksum_for:
                    checksum_path = Path(directory) / asset["name"]
                    artifact_path = Path(directory) / checksum_for
                    digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
                    published_digest = checksum_path.read_text(encoding="utf-8").strip().split()[0].lower()
                    if len(published_digest) != 64 or any(
                        character not in "0123456789abcdef" for character in published_digest
                    ):
                        raise ValueError(f"{repo}:{asset['name']} is not a SHA-256 checksum")
                    if published_digest != digest:
                        raise ValueError(f"{repo}:{asset['name']} does not match SHA-256 of {checksum_for}")
                signature_for = asset.get("signature_for")
                if signature_for:
                    signed_asset = next(
                        (
                            artifact
                            for artifact in component["record"]["artifacts"]
                            if urlparse(artifact["url"]).path.rsplit("/", 1)[-1] == signature_for
                        ),
                        None,
                    )
                    if not signed_asset or not signed_asset.get("signature_checksum"):
                        raise ValueError(f"{repo}:{asset['name']} has no matching feed signature checksum")
                    published_signature = (Path(directory) / asset["name"]).read_text(
                        encoding="utf-8"
                    ).strip()
                    if published_signature != signed_asset["signature_checksum"]:
                        raise ValueError(f"{repo}:{asset['name']} differs from the feed signature checksum")


def publish_releases(manifest: dict[str, Any]) -> None:
    for component in manifest["components"]:
        if not component["build"] or component["id"] == "platform":
            continue
        repo = repository(component)
        release = json.loads(gh("release", "view", component["tag"], "--repo", repo, "--json", "isDraft"))
        if release.get("isDraft"):
            gh("release", "edit", component["tag"], "--repo", repo, "--draft=false")


def dispatch_platform_promotion(manifest: dict[str, Any], release_run_id: str) -> None:
    component = next(entry for entry in manifest["components"] if entry["id"] == "platform")
    payload = {
        "release_id": manifest["release_id"],
        "release_run_id": release_run_id,
        "version": manifest["version"],
        "source_ref": component["source_ref"],
        "tag": component["tag"],
    }
    body = json.dumps({"event_type": "release-promote", "client_payload": payload})
    gh("api", "--method", "POST", f"repos/{repository(component)}/dispatches", "--input", "-", input_text=body)


def ensure_source_tag(component: dict[str, Any]) -> None:
    """Create a missing source-only tag, or ensure it already names the pinned commit."""
    repo = repository(component)
    tagged_sha = resolve_tag_commit(repo, component["tag"])
    if tagged_sha == component["source_ref"]:
        return
    if tagged_sha is not None:
        raise ValueError(f"{repo}:{component['tag']} points to {tagged_sha}, not {component['source_ref']}")

    gh(
        "api",
        "--method",
        "POST",
        f"repos/{repo}/git/refs",
        "-f",
        f"ref=refs/tags/{component['tag']}",
        "-f",
        f"sha={component['source_ref']}",
    )
    tagged_sha = resolve_tag_commit(repo, component["tag"])
    if tagged_sha != component["source_ref"]:
        raise ValueError(f"failed to create {repo}:{component['tag']} at the pinned commit")


def wait_for_platform_promotion(release_run_id: str, timeout_seconds: int) -> None:
    # Promotion has a distinct run title so it cannot be confused with the candidate build.
    deadline = time.monotonic() + timeout_seconds
    repo = "Guardian-Parental-Controls/platform"
    while time.monotonic() < deadline:
        runs = json.loads(
            gh(
                "run", "list", "--repo", repo, "--workflow", "server-image.yml",
                "--event", "repository_dispatch", "--limit", "30", "--json",
                "databaseId,status,conclusion,displayTitle",
            )
        )
        run = next(
            (item for item in runs if item.get("displayTitle") == f"Promote server image {release_run_id}"),
            None,
        )
        if run and run["status"] == "completed":
            if run.get("conclusion") != "success":
                raise RuntimeError(f"platform image promotion failed (run {run['databaseId']})")
            return
        time.sleep(15)
    raise TimeoutError("timed out waiting for platform image promotion")


def preflight(manifest: dict[str, Any], components_dir: Path) -> None:
    check_feed_versions(manifest, components_dir)
    for component in manifest["components"]:
        check_source_ref(component)
    platform = next(entry for entry in manifest["components"] if entry["id"] == "platform")
    check_commit_and_ci(
        f"{OWNER}/translations",
        platform["translations_ref"],
    )


def prepare(manifest: dict[str, Any], components_dir: Path, release_run_id: str) -> None:
    check_feed_versions(manifest, components_dir)
    stage_candidate_releases(manifest, release_run_id)
    for component in manifest["components"]:
        ensure_source_tag(component)
    verify_draft_releases(manifest)
    stage_records(manifest, components_dir)


def promote(manifest: dict[str, Any], release_run_id: str, timeout_seconds: int) -> None:
    verify_draft_releases(manifest)
    for component in manifest["components"]:
        ensure_source_tag(component)
    dispatch_platform_promotion(manifest, release_run_id)
    wait_for_platform_promotion(release_run_id, timeout_seconds)
    publish_releases(manifest)


def finalize(manifest: dict[str, Any], release_run_id: str, components_dir: Path, timeout_seconds: int) -> None:
    prepare(manifest, components_dir, release_run_id)
    promote(manifest, release_run_id, timeout_seconds)


def run(manifest_path: Path, components_dir: Path, timeout_seconds: int) -> None:
    manifest = load_manifest(manifest_path)
    preflight(manifest, components_dir)
    release_run_id = f"{manifest['release_id']}-{os.environ['GITHUB_RUN_ID']}"
    dispatch_builds(manifest, release_run_id)
    wait_for_builds(manifest, release_run_id, timeout_seconds)
    finalize(manifest, release_run_id, components_dir, timeout_seconds)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--components", type=Path, default=Path("components"))
    parser.add_argument("--timeout-seconds", type=int, default=7200)
    parser.add_argument(
        "--action",
        choices=[
            "preflight", "dispatch", "wait", "stage-candidates", "verify",
            "prepare", "promote", "finalize",
        ],
    )
    parser.add_argument("--release-run-id")
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    manifest = load_manifest(args.manifest)
    if args.validate_only:
        print(f"Validated release {manifest['version']}")
        return 0
    release_run_id = args.release_run_id
    if args.action in {
        "dispatch", "wait", "stage-candidates", "prepare", "promote", "finalize"
    } or args.action is None:
        release_run_id = release_run_id or (
            f"{manifest['release_id']}-{os.environ['GITHUB_RUN_ID']}"
        )
    if args.action == "preflight":
        preflight(manifest, args.components)
    elif args.action == "dispatch":
        dispatch_builds(manifest, release_run_id)
    elif args.action == "wait":
        wait_for_builds(manifest, release_run_id, args.timeout_seconds)
    elif args.action == "stage-candidates":
        stage_candidate_releases(manifest, release_run_id)
        for component in manifest["components"]:
            ensure_source_tag(component)
        args.manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    elif args.action == "verify":
        verify_draft_releases(manifest)
    elif args.action == "prepare":
        prepare(manifest, args.components, release_run_id or "")
    elif args.action == "promote":
        promote(manifest, release_run_id, args.timeout_seconds)
    elif args.action == "finalize":
        finalize(manifest, release_run_id, args.components, args.timeout_seconds)
    else:
        run(args.manifest, args.components, args.timeout_seconds)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, TimeoutError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error
