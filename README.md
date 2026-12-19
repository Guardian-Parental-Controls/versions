# Guardian versions

This repository publishes the Guardian component version feed. The component
records under `components/` are its source of truth; `feed.json` is generated
from those records.

## Requesting a coordinated release

1. Open a **[Release] Request coordinated release** issue in this repository.
   The workflow authorizes organization owners/members and repository
   collaborators with write/maintain/admin access. The version is not entered
   in the issue: it is computed from Conventional Commits in `platform` since
   the last coordinated release and then mirrored across all components.
2. The workflow pins the current green source revisions, updates one progress
   comment, builds the platform and agent candidates, verifies artifacts and
   checksums, and publishes the component releases.
3. Release Please opens a pull request in this repository. The PR contains the
   updated component records and feed, advances `release-baselines.json`, and
   includes aggregated notes from the agents, docs, platform, and translations
   repositories. The request issue is closed after the PR is ready.
   Before opening the next PR, Release Please tags and publishes any previously
   merged release PR. Do not disable GitHub release creation: an untagged merged
   PR blocks subsequent release PRs.

If a Release Please PR is already open when a request is processed, the new
issue is closed without starting another release. If a release fails, its
progress comment records the failure and the issue remains open for a workflow
rerun.

`release-baselines.json` records the source commit included for every
repository in the last coordinated release. The next PR advances these pins;
the notes are generated from each previous baseline to the newly pinned source
commit. Do not hand-edit `components/*.json`, `feed.json`, or the baseline file.

## GitHub App setup

Configure `GUARDIAN_VERSIONS_APP_ID` and `GUARDIAN_VERSIONS_PRIVATE_KEY` for the
release App. Install it on `versions`, `agent-common`, `agent-linux`,
`agent-windows`, `agent-android`, `platform`, `docs`, and `translations`. It
needs read access to source contents/checks; actions and contents write access
on the build/release repositories; and issues, pull requests, and contents
write access on `versions`. Workflow jobs mint separate short-lived tokens
with narrower repository scopes.

The coordinator creates a small release-receipt commit on `versions/main` so
Release Please has a `Release-As` commit to process. Branch protection must
permit this App to fast-forward the receipt commit (or explicitly allow it to
bypass the applicable rule). Release data itself is added only to the
Release-Please PR branch, not committed to `main` before review.

GitHub Releases and the container registry cannot be promoted as one atomic
transaction. Candidate builds and asset checks complete before publication;
the feed remains unchanged until the Release Please PR is merged. If a workflow
fails, rerun the same issue workflow; pinned inputs and the single progress
comment support safe retries.

## Local validation

```bash
python -m pip install -r requirements-dev.txt
python scripts/compile_feed.py
python -m jsonschema --instance feed.json schema/feed.schema.json
python -m pytest -q
```

The public feed is available at:
<https://guardian-parental-controls.github.io/versions/feed.json>
