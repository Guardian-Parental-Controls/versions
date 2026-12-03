#!/usr/bin/env python3
"""Validate coordinated release manifests and atomically stage feed records."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from compile_feed import parse_version

OWNER = "Guardian-Parental-Controls"
COMPONENTS = {
    "agent-common",
    "agent-linux",
    "agent-windows",
    "agent-android",
    "platform",
}
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
BUILD_COMPONENTS = COMPONENTS - {"agent-common"}


def _asset_name(url: str, component_id: str, field: str, tag: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != "github.com":
        raise ValueError(f"{component_id}: {field} must be an HTTPS GitHub release URL")
    prefix = f"/{OWNER}/{component_id}/releases/download/"
    if not parsed.path.startswith(f"{prefix}{tag}/"):
        raise ValueError(f"{component_id}: {field} must point to release {tag}")
    return parsed.path.rsplit("/", 1)[-1]


def load_manifest(path: Path) -> dict[str, Any]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    version = str(manifest.get("version", ""))
    parse_version(version)
    if manifest.get("release_id") != version:
        raise ValueError("release_id must match the release version")

    entries = manifest.get("components")
    if not isinstance(entries, list):
        raise ValueError("components must be a list")
    by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each component entry must be an object")
        component_id = entry.get("id")
        if component_id not in COMPONENTS:
            raise ValueError(f"unsupported component: {component_id}")
        if component_id in by_id:
            raise ValueError(f"duplicate component: {component_id}")
        if not COMMIT_RE.fullmatch(str(entry.get("source_ref", ""))):
            raise ValueError(f"{component_id}: source_ref must be a full commit SHA")
        if entry.get("tag") != f"v{version}":
            raise ValueError(f"{component_id}: tag must be v{version}")
        if not isinstance(entry.get("build"), bool):
            raise ValueError(f"{component_id}: build must be a boolean")
        expected_assets = entry.get("expected_assets")
        if not isinstance(expected_assets, list):
            raise ValueError(f"{component_id}: expected_assets must be a list")
        names = [asset.get("name") for asset in expected_assets if isinstance(asset, dict)]
        if len(names) != len(expected_assets) or any(not name for name in names):
            raise ValueError(f"{component_id}: each expected asset needs a name")
        if len(set(names)) != len(names):
            raise ValueError(f"{component_id}: duplicate expected asset names")
        if any("/" in name or "\\" in name or name in {".", ".."} for name in names):
            raise ValueError(f"{component_id}: expected asset names must be plain filenames")
        if not entry["build"] and expected_assets:
            raise ValueError(f"{component_id}: non-build components cannot expect assets")

        record = entry.get("record")
        if not isinstance(record, dict):
            raise ValueError(f"{component_id}: record must be an object")
        if record.get("version") != version:
            raise ValueError(f"{component_id}: record version must match release version")
        expected_repository = f"https://github.com/{OWNER}/{component_id}"
        if record.get("repository") != expected_repository:
            raise ValueError(f"{component_id}: repository must be {expected_repository}")
        if not isinstance(record.get("artifacts"), list):
            raise ValueError(f"{component_id}: record artifacts must be a list")
        if any(not isinstance(artifact, dict) for artifact in record["artifacts"]):
            raise ValueError(f"{component_id}: every record artifact must be an object")

        if entry["build"] != (component_id in BUILD_COMPONENTS):
            raise ValueError(f"{component_id}: build must be {component_id in BUILD_COMPONENTS}")
        if component_id == "platform":
            translations_ref = entry.get("translations_ref")
            if not COMMIT_RE.fullmatch(str(translations_ref or "")):
                raise ValueError("platform: translations_ref must be a full commit SHA")
            if record.get("translations_revision") != translations_ref:
                raise ValueError("platform: feed translations_revision must match translations_ref")
            if expected_assets:
                raise ValueError("platform: expected_assets must be empty; the image is verified separately")
            artifacts = record["artifacts"]
            if len(artifacts) != 1 or not isinstance(artifacts[0], dict) or artifacts[0].get("url") != (
                f"ghcr.io/guardian-parental-controls/platform-server:v{version}"
            ):
                raise ValueError("platform: record must contain the versioned platform-server image")
        elif component_id == "agent-common":
            if expected_assets or record["artifacts"]:
                raise ValueError("agent-common: source-only component cannot declare release assets")
        else:
            if not expected_assets:
                raise ValueError(f"{component_id}: build components must declare expected assets")
            expected_names = {asset["name"] for asset in expected_assets}
            referenced_names: set[str] = set()
            for artifact in record["artifacts"]:
                if not isinstance(artifact, dict) or not isinstance(artifact.get("url"), str):
                    raise ValueError(f"{component_id}: every artifact needs a URL")
                artifact_name = _asset_name(
                    artifact["url"], component_id, "artifact URL", entry["tag"]
                )
                referenced_names.add(artifact_name)
                if "checksum_url" in artifact:
                    if not isinstance(artifact["checksum_url"], str):
                        raise ValueError(f"{component_id}: checksum_url must be a string")
                    checksum_name = _asset_name(
                        artifact["checksum_url"], component_id, "checksum URL", entry["tag"]
                    )
                    checksum_asset = next(
                        (asset for asset in expected_assets if asset["name"] == checksum_name),
                        None,
                    )
                    if not checksum_asset or checksum_asset.get("checksum_for") != artifact_name:
                        raise ValueError(
                            f"{component_id}: checksum_url must have a matching checksum_for asset"
                        )
                    referenced_names.add(checksum_name)
                if "signature_checksum" in artifact and (
                    not isinstance(artifact["signature_checksum"], str)
                    or not artifact["signature_checksum"].strip()
                ):
                    raise ValueError(f"{component_id}: signature_checksum must be a non-empty string")
            for asset in expected_assets:
                checksum_for = asset.get("checksum_for")
                signature_for = asset.get("signature_for")
                if checksum_for and checksum_for not in expected_names:
                    raise ValueError(f"{component_id}: checksum_for references an undeclared asset")
                if signature_for:
                    if signature_for not in expected_names:
                        raise ValueError(f"{component_id}: signature_for references an undeclared asset")
                    if not any("signature_checksum" in artifact for artifact in record["artifacts"]):
                        raise ValueError(f"{component_id}: signature asset needs a feed signature_checksum")
            signature_asset_names = {
                asset["name"] for asset in expected_assets if asset.get("signature_for")
            }
            if referenced_names | signature_asset_names != expected_names:
                raise ValueError(
                    f"{component_id}: expected assets must match the assets described by feed records"
                )
        by_id[component_id] = entry

    missing = COMPONENTS - by_id.keys()
    if missing:
        raise ValueError(f"release is missing components: {', '.join(sorted(missing))}")
    return manifest


def stage_records(manifest: dict[str, Any], components_dir: Path) -> list[Path]:
    """Write records only after validating the complete release set."""
    pending: dict[Path, str] = {}
    for entry in manifest["components"]:
        component_id = entry["id"]
        output = components_dir / f"{component_id}.json"
        record = entry["record"]
        if output.exists():
            current = json.loads(output.read_text(encoding="utf-8"))
            current_version = parse_version(str(current.get("version", "")))
            new_version = parse_version(str(record["version"]))
            if new_version < current_version:
                raise ValueError(f"{component_id}: refusing to downgrade the feed")
            if new_version == current_version and current != record:
                raise ValueError(f"{component_id}: refusing to replace a different record at the same version")
        pending[output] = json.dumps(record, indent=2, sort_keys=True) + "\n"

    components_dir.mkdir(parents=True, exist_ok=True)
    for output, content in pending.items():
        output.write_text(content, encoding="utf-8")
    return list(pending)


def check_feed_versions(manifest: dict[str, Any], components_dir: Path) -> None:
    for entry in manifest["components"]:
        output = components_dir / f"{entry['id']}.json"
        if not output.exists():
            continue
        current = json.loads(output.read_text(encoding="utf-8"))
        current_version = parse_version(str(current.get("version", "")))
        new_version = parse_version(str(entry["record"]["version"]))
        if new_version < current_version:
            raise ValueError(f"{entry['id']}: refusing to downgrade the feed")
        if new_version == current_version and current != entry["record"]:
            raise ValueError(f"{entry['id']}: refusing to replace a different record at the same version")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--components", type=Path, default=Path("components"))
    parser.add_argument("--stage-records", action="store_true")
    args = parser.parse_args()
    manifest = load_manifest(args.manifest)
    if args.stage_records:
        stage_records(manifest, args.components)
    print(f"Validated release {manifest['version']} ({len(manifest['components'])} components)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
