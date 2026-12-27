# Reviewed upstream updates and releases tooling

The fork follows stable numeric releases from
`OpenEPaperLink/Home_Assistant_Integration`. `upstream_state.json` pins the last
reviewed official tag and commit. Fork versions use `<official-version>.<counter>`:
`4.0.4.1` sorts after `4.0.4` with Home Assistant's AwesomeVersion. A new accepted
official release starts at counter `1`; reviewed fork-only releases can increment
that counter in the manifest.

## Workflow interface

`Reviewed upstream updates and releases` runs daily at 06:23 UTC and supports manual dispatch on
`main` in `DrBlokmeister/Home_Assistant_Integration` only:

- `dry_run` defaults to `true`. Preparation, artifact verification and both HA
  compatibility jobs run, with no branch, tag or release writes.
- `publish_current` defaults to `false`. Set it to `true` to validate/release the
  already reviewed current base, including the first `4.0.4.1` release and a retry
  after an interrupted publication. Run a dry run first, then dispatch with
  `dry_run=false,publish_current=true` to publish.
- A scheduled run opens a draft update PR only after every compatibility gate
  succeeds. Review and merge that PR with a merge commit, then use the manual
  publish-current dispatch to release it. An unchanged official tag is a no-op. No Home Assistant
  installation, reload, AP action or tag write is performed.

Preparation uses trusted scripts from the workflow base, resolves the official
release tag to its peeled commit SHA, checks ancestry, and merges without resets.
Version-only manifest conflicts retain the fork's reviewed metadata. Upstream
changes to `.github/`, `tests/` and release-please metadata are ignored and the
fork's files restored exactly; these upstream files never become candidate code
or trusted test machinery. Other protected paths, manifest metadata/runtime
requirements changes, nonregular files, moved tags and code conflicts require
manual review. Test dependency/lock changes also require review. The automation
does not overwrite custom patches to resolve a code conflict.

Before candidate code executes, a separate read-only preparation job seals the
candidate commit, inert Git bundle, HACS zip and metadata digest into one immutable
Actions artifact. Separate read-only Linux jobs test that exact commit with
`uv==0.12.1`, Python 3.14.2 and the locked HA 2026.11.0 environment. The current-HA
job then installs HA/pytest-homeassistant 2026.12.2 with `uv --no-config` and asserts
both the package version and `homeassistant.const.__version__`. It deliberately
does not invoke `uv run` afterward, which would reapply the minimum-version lock.
Both jobs run manifest/HACS/version/dependency checks, lint, formatting, mypy,
offline pipeline tests and the whole integration suite including `test_multi_ap`.
The current-HA package resolution is explicit but not a second frozen lock; exact
minimum dependencies remain locked. Update this reviewed matrix when supporting
new HA versions.

The proposal job has scoped write permissions to push one candidate branch and
open a draft PR. It verifies the same sealed artifacts and checks the current
main base first. Repeated proposals are deduplicated. The final manual publishing
job has scoped content write permissions. It never checks out or
executes candidate code. Trusted base tooling validates the sealed metadata,
bundle ancestry, allowed Git changes and every archive member against Git blobs.
It checks remote `main` and any existing release tag, then atomically pushes a
fast-forward branch update plus immutable lightweight version tag. Races fail
without a force push. The release starts as a draft, receives its verified zip,
and becomes published only after upload. Repeating an already published version
leaves it unchanged. An interrupted draft is recoverable with `publish_current`;
a new commit needs a new fork version if the old version tag already exists.

GitHub repository settings must permit Actions to write contents, and rules for
`main`/release tags must allow this bot's fast-forward atomic push. A rule blocking
the push causes a failed run; the script does not bypass protections. No PAT,
release-please secret or deployment secret is required. Review the normal Actions
logs and compatibility job summaries for failed gates. The inherited release and
release-please writers are disabled, and validation actions are pinned to commits.

## Local checks

From the repository root, with the reviewed development environment installed:

```text
python -m unittest discover -s scripts/tests -v
uv run --locked python scripts/upstream_release.py metadata
uv run --locked ruff check scripts
uv run --locked ruff format --check scripts
```

The pipeline tests use disposable local Git repositories and offline fixtures;
they do not contact GitHub, HA or APs. They cover merged version conflicts,
protected CI/test retention, code conflicts, changed dependencies, moved tags,
no-op detection, archive tampering, unsafe Git file modes, main races and tag
collisions. Manual real-release replay of the official 4.0.4 release commit also
passed with an independent fork patch retained and all inert artifacts verified.
See the Actions run for each published tag for hosted validation evidence.
