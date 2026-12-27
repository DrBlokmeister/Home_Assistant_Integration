"""Fail-closed upstream release preparation and inert publication verification.

Run trusted copies of this file from the workflow checkout, never from a candidate.
No candidate Python or hooks run in the privileged publishing job.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import urllib.request
import zipfile
from pathlib import Path

UPSTREAM = "OpenEPaperLink/Home_Assistant_Integration"
FORK = "DrBlokmeister/Home_Assistant_Integration"
MANIFEST = "custom_components/open_epaper_link/manifest.json"
STATE = "scripts/upstream_state.json"
NUMERIC_TAG = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")


def git(root: Path, *args: str) -> str:
    """Use Git's plumbing without user hooks or replacement objects."""
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "--no-replace-objects", *args],
        cwd=root,
        text=True,
    ).strip()


def json_at(root: Path, ref: str, path: str) -> dict:
    return json.loads(git(root, "show", f"{ref}:{path}"))


def fail(message: str) -> None:
    raise SystemExit(f"::error::{message}")


def validate_tag(tag: str) -> str:
    if not NUMERIC_TAG.fullmatch(tag):
        fail("Upstream release must have a stable numeric major.minor.patch tag")
    return tag.removeprefix("v")


def upstream_path_allowed(path: str) -> bool:
    """Changes to executable CI, dependencies and trusted tests require review."""
    return path.startswith("custom_components/open_epaper_link/") or (
        path in {"README.md", "CHANGELOG.md"}
        or (path.startswith("docs/") and path.endswith((".md", ".png", ".jpg")))
    )


def ignored_upstream_path(path: str) -> bool:
    """Keep the fork's trusted CI, tests and release machinery unchanged."""
    return path.startswith((".github/", "tests/")) or path in {
        ".release-please-manifest.json",
        ".release-please-config.json",
        "release-please-config.json",
    }


def check_delta(
    root: Path,
    old: str,
    new: str,
    *,
    candidate: bool = False,
    upstream_diff: bool = False,
) -> None:
    for path in git(root, "diff", "--name-only", old, new).splitlines():
        if candidate and path == STATE:
            continue
        if upstream_diff and ignored_upstream_path(path):
            continue  # Ignored, never adopted into the fork candidate.
        if not upstream_path_allowed(path):
            fail(f"Manual review required: protected path changed: {path}")
        modes = git(root, "ls-tree", new, "--", path)
        if modes and not modes.startswith("100644 "):
            fail(f"Manual review required: non-regular file: {path}")
    before = json_at(root, old, MANIFEST)
    after = json_at(root, new, MANIFEST)
    # Dependency, discovery or integration metadata changes need a reviewed lock
    # update. Only the version may be changed automatically.
    if {k: v for k, v in before.items() if k != "version"} != {
        k: v for k, v in after.items() if k != "version"
    }:
        fail("Manual review required: manifest metadata or requirements changed")


def metadata_check(root: Path) -> None:
    manifest = json.loads((root / MANIFEST).read_text())
    hacs = json.loads((root / "hacs.json").read_text())
    if manifest.get("domain") != "open_epaper_link" or not manifest.get("config_flow"):
        fail("Invalid integration manifest domain/config flow")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[1-9][0-9]*", manifest["version"]):
        fail(
            "Fork version must be upstream.major.minor.patch plus numeric fork counter"
        )
    if hacs.get("homeassistant") != "2026.11.0":
        fail("HACS minimum must match the locked minimum test environment 2026.11.0")
    import tomllib

    project = tomllib.loads((root / "pyproject.toml").read_text())
    lock = tomllib.loads((root / "uv.lock").read_text())
    if "homeassistant==2026.11.0" not in project["tool"]["uv"]["override-dependencies"]:
        fail("Minimum HA environment override differs from release gate")
    packages = {p["name"]: p["version"] for p in lock["package"] if "version" in p}
    if packages.get("homeassistant") != "2026.11.0":
        fail("uv.lock does not pin the minimum tested Home Assistant")
    from packaging.requirements import Requirement

    for text in manifest["requirements"]:
        requirement = Requirement(text)
        if requirement.url or requirement.name not in packages:
            fail(f"Unreviewed/unlocked manifest dependency: {requirement.name}")
        if not requirement.specifier.contains(packages[requirement.name]):
            fail(f"Manifest dependency differs from lock: {requirement.name}")


def prepare(root: Path, output: Path, publish_current: bool) -> None:
    output.mkdir(parents=True, exist_ok=True)
    base = git(root, "rev-parse", "HEAD")
    state = json_at(root, base, STATE)
    if publish_current:
        tag = state["tag"]
    else:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{UPSTREAM}/releases/latest",
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "oepl-fork-release",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            release = json.load(response)
        if release["draft"] or release["prerelease"]:
            fail("Refusing a draft or prerelease")
        tag = release["tag_name"]
    version = validate_tag(tag)
    git(
        root,
        "fetch",
        "--no-tags",
        f"https://github.com/{UPSTREAM}.git",
        f"refs/tags/{tag}",
    )
    upstream = git(root, "rev-parse", "FETCH_HEAD^{commit}")
    if tag == state["tag"] and upstream != state["sha"]:
        fail("Previously pinned upstream tag moved; manual review required")
    if json_at(root, upstream, MANIFEST).get("version") != version:
        fail("Official tag and upstream manifest version disagree")
    if not publish_current and upstream == state["sha"]:
        print(f"Official {tag} at {upstream} is already included in the fork")
        (output / "noop").write_text("Already synchronized\n")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as handle:
            handle.write("changed=false\n")
        return
    if publish_current and upstream != state["sha"]:
        fail("Current publication must match the reviewed upstream pin")
    if not publish_current:
        if tuple(map(int, version.split("."))) <= tuple(
            map(int, validate_tag(state["tag"]).split("."))
        ):
            fail("Upstream release is not newer than the reviewed pin")
        git(root, "merge-base", "--is-ancestor", state["sha"], upstream)
        check_delta(root, state["sha"], upstream, upstream_diff=True)
        # Never reset the fork. A merge conflict stops the run, preserving patches.
        git(root, "config", "user.name", "github-actions[bot]")
        git(
            root,
            "config",
            "user.email",
            "41898282+github-actions[bot]@users.noreply.github.com",
        )
        merge = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "--no-replace-objects",
                "merge",
                "--no-ff",
                "--no-commit",
                upstream,
            ],
            cwd=root,
            check=False,
        )
        if merge.returncode:
            conflicts = git(root, "diff", "--name-only", "--diff-filter=U").splitlines()
            if not conflicts or any(
                path != MANIFEST and not ignored_upstream_path(path)
                for path in conflicts
            ):
                fail("Upstream merge conflict; manual review required")
        # Keep trusted fork tests/CI. Do not execute/adopt upstream test changes.
        ignored = [
            path
            for path in git(root, "diff", "--cached", "--name-only", base).splitlines()
            if ignored_upstream_path(path)
        ]
        for path in ignored:
            git(root, "restore", "--source", base, "--staged", "--worktree", "--", path)
        # Version drift is expected; preserve reviewed fork metadata verbatim.
        (root / MANIFEST).write_text(
            json.dumps(json_at(root, base, MANIFEST), indent=2) + "\n"
        )
        manifest = json.loads((root / MANIFEST).read_text())
        manifest["version"] = f"{version}.1"
        (root / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
        (root / STATE).write_text(
            json.dumps({"tag": tag, "sha": upstream}, indent=2) + "\n"
        )
        git(root, "add", "--", MANIFEST, STATE)
        git(root, "commit", "-m", f"Synchronize official {tag}; fork {version}.1")
        check_delta(root, base, "HEAD", candidate=True)
    head = git(root, "rev-parse", "HEAD")
    check_delta(root, base, head, candidate=True)
    fork_version = json_at(root, head, MANIFEST)["version"]
    if not re.fullmatch(re.escape(version) + r"\.[1-9][0-9]*", fork_version):
        fail("Fork manifest version does not match the pinned official release")
    git(root, "update-ref", "refs/heads/oepl-candidate", head)
    git(
        root,
        "bundle",
        "create",
        str(output / "candidate.bundle"),
        "refs/heads/oepl-candidate",
    )
    metadata = {
        "base": base,
        "head": head,
        "upstream": upstream,
        "tag": tag,
        "version": fork_version,
    }
    (output / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as handle:
        handle.write("changed=true\n")


def package(root: Path, output: Path) -> None:
    """Package only tracked regular integration files."""
    metadata = json.loads((output / "metadata.json").read_text())
    if git(root, "rev-parse", "HEAD") != metadata["head"]:
        fail("Candidate changed during testing")
    data = git(
        root,
        "ls-tree",
        "-r",
        metadata["head"],
        "--",
        "custom_components/open_epaper_link/",
    )
    with zipfile.ZipFile(
        output / "open_epaper_link.zip", "w", zipfile.ZIP_DEFLATED
    ) as archive:
        for line in data.splitlines():
            mode, kind, rest = line.split(" ", 2)
            oid, path = rest.split("\t", 1)
            if mode != "100644" or kind != "blob":
                fail("Integration archive contains non-regular files")
            blob = subprocess.check_output(["git", "cat-file", "blob", oid], cwd=root)
            archive.writestr(
                path.removeprefix("custom_components/open_epaper_link/"), blob
            )
    metadata["zip_sha256"] = hashlib.sha256(
        (output / "open_epaper_link.zip").read_bytes()
    ).hexdigest()
    (output / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")


def verify(root: Path, output: Path, expected_base: str) -> dict:
    """Validate inert tested objects before giving Git/gh write credentials."""
    metadata = json.loads((output / "metadata.json").read_text())
    if set(metadata) != {"base", "head", "upstream", "tag", "version", "zip_sha256"}:
        fail("Invalid publication metadata")
    for name in ("base", "head", "upstream"):
        if not SHA.fullmatch(metadata[name]):
            fail("Invalid object ID")
    if (
        metadata["base"] != expected_base
        or git(root, "rev-parse", "HEAD") != expected_base
    ):
        fail("Run base differs from trusted workflow base")
    validate_tag(metadata["tag"])
    if not re.fullmatch(
        re.escape(validate_tag(metadata["tag"])) + r"\.[1-9][0-9]*", metadata["version"]
    ):
        fail("Invalid fork release version")
    git(root, "bundle", "verify", str(output / "candidate.bundle"))
    git(
        root,
        "fetch",
        "--no-tags",
        str(output / "candidate.bundle"),
        "refs/heads/oepl-candidate",
    )
    if git(root, "rev-parse", "FETCH_HEAD") != metadata["head"]:
        fail("Bundle head differs from tested candidate")
    git(root, "merge-base", "--is-ancestor", expected_base, metadata["head"])
    git(root, "merge-base", "--is-ancestor", metadata["upstream"], metadata["head"])
    check_delta(root, expected_base, metadata["head"], candidate=True)
    state = json_at(root, metadata["head"], STATE)
    if state != {"sha": metadata["upstream"], "tag": metadata["tag"]}:
        fail("Candidate upstream pin mismatch")
    if json_at(root, metadata["head"], MANIFEST)["version"] != metadata["version"]:
        fail("Candidate manifest version mismatch")
    archive_path = output / "open_epaper_link.zip"
    if hashlib.sha256(archive_path.read_bytes()).hexdigest() != metadata["zip_sha256"]:
        fail("Tested archive checksum mismatch")
    # Verify the zip against Git blobs instead of trusting an executable packager.
    expected = {}
    for line in git(
        root,
        "ls-tree",
        "-r",
        metadata["head"],
        "--",
        "custom_components/open_epaper_link/",
    ).splitlines():
        mode, kind, rest = line.split(" ", 2)
        oid, path = rest.split("\t", 1)
        if mode != "100644" or kind != "blob":
            fail("Unsafe archive object")
        expected[path.removeprefix("custom_components/open_epaper_link/")] = oid
    with zipfile.ZipFile(archive_path) as archive:
        if len(archive.namelist()) != len(expected) or set(archive.namelist()) != set(
            expected
        ):
            fail("Archive file set mismatch")
        for name, oid in expected.items():
            blob = subprocess.check_output(["git", "cat-file", "blob", oid], cwd=root)
            if archive.read(name) != blob:
                fail("Archive contents differ from tested commit")
    return metadata


def propose(root: Path, output: Path, expected_base: str) -> None:
    """Open one draft PR for the tested update without changing main or a release."""
    if os.environ.get("GITHUB_REPOSITORY") != FORK:
        fail("Proposals are restricted to the configured personal fork")
    metadata = verify(root, output, expected_base)
    remote = git(root, "ls-remote", "origin", "refs/heads/main").split()[0]
    if remote != expected_base:
        fail("main moved after tests; rerun against the new base")
    branch = f"upstream-release/{metadata['version']}-{metadata['upstream'][:12]}"
    existing = subprocess.check_output(
        [
            "gh",
            "api",
            "--method",
            "GET",
            f"repos/{FORK}/pulls",
            "-f",
            "state=all",
            "-f",
            "base=main",
            "-f",
            f"head={FORK.split('/')[0]}:{branch}",
            "--jq",
            ".[0].html_url // empty",
        ],
        text=True,
    ).strip()
    if existing:
        print(f"Update already proposed: {existing}")
        return
    existing_branch = git(root, "ls-remote", "origin", f"refs/heads/{branch}")
    if existing_branch:
        # A previous push may have succeeded before PR creation failed.
        # Only reuse a branch whose ancestry and tree match the tested content.
        previous = existing_branch.split()[0]
        if not SHA.fullmatch(previous):
            fail("Invalid existing proposal commit")
        git(root, "fetch", "--no-tags", "origin", f"refs/heads/{branch}")
        if git(root, "rev-parse", "FETCH_HEAD") != previous:
            fail("Proposal branch moved during verification")
        git(root, "merge-base", "--is-ancestor", expected_base, previous)
        if git(root, "rev-parse", f"{previous}^{{tree}}") != git(
            root, "rev-parse", f"{metadata['head']}^{{tree}}"
        ):
            fail("Existing proposal differs from tested content; review required")
    else:
        git(root, "push", "origin", f"{metadata['head']}:refs/heads/{branch}")
    notes = output / "update-pr.md"
    notes.write_text(
        f"Merge official {metadata['tag']} ({metadata['upstream']}) into the fork.\n\n"
        f"Candidate {metadata['head']} passed both Home Assistant compatibility gates, "
        "including the installed component ZIP. Review the diff and approve PR checks "
        "if GitHub requests it. Use a merge commit to retain upstream ancestry.\n\n"
        "After review and merge, publish manually with dry_run=false and "
        "publish_current=true.\n"
    )
    subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            FORK,
            "--base",
            "main",
            "--head",
            branch,
            "--draft",
            "--title",
            f"Merge official OpenEPaperLink {metadata['tag']}",
            "--body-file",
            str(notes),
        ],
        check=True,
    )


def publish(root: Path, output: Path, expected_base: str) -> None:
    if os.environ.get("GITHUB_REPOSITORY") != FORK:
        fail("Publication is restricted to the configured personal fork")
    metadata = verify(root, output, expected_base)
    remote = git(root, "ls-remote", "origin", "refs/heads/main").split()[0]
    tag = metadata["version"]
    existing = git(root, "ls-remote", "origin", f"refs/tags/{tag}")
    if existing:
        if existing.split()[0] != metadata["head"]:
            fail("Release tag already exists at another commit")
        if remote != metadata["head"]:
            fail("Existing tag is not the current main candidate; review required")
    else:
        if remote != expected_base:
            fail("main moved after tests; rerun against the new base")
        git(root, "update-ref", f"refs/tags/{tag}", metadata["head"])
        # Atomic, fast-forward-only update. No force/lease and no candidate hooks.
        git(
            root,
            "push",
            "--atomic",
            "origin",
            f"{metadata['head']}:refs/heads/main",
            f"refs/tags/{tag}",
        )
    notes = output / "release-notes.md"
    notes.write_text(
        f"Upstream {metadata['tag']} ({metadata['upstream']}).\n\n"
        f"Tested fork commit {metadata['head']}.\n\n"
        f"Archive SHA-256 `{metadata['zip_sha256']}`.\n\n"
        "Requires HA Core 2026.11.0 or later. Tested on 2026.11.0 and 2026.12.2. "
        "Review the README migration and backup notes before upgrading from 3.x. "
        "Keep existing integration entries.\n\n"
        "Retired 3.x counter/light registry rows, hidden tag devices, and legacy "
        "storage are retained. The retired features remain unavailable in 4.x. "
        "Keep a fresh restorable HA backup including Recorder and the original files. "
        "The 4.x entry/registry migration requires the matching backup to roll back "
        "to 3.x. Pause image automations and verify APs before resuming writes.\n\n"
        "Automated Home Assistant compatibility, offline protocol "
        "and multi-AP gates passed. "
        "No live Home Assistant deployment or tag writes were performed.\n"
    )
    common = ["--repo", FORK]
    result = subprocess.run(
        ["gh", "release", "view", tag, *common], capture_output=True
    )
    if result.returncode:
        subprocess.run(
            [
                "gh",
                "release",
                "create",
                tag,
                "--verify-tag",
                "--draft",
                "--title",
                tag,
                "--notes-file",
                str(notes),
                *common,
            ],
            check=True,
        )
    else:
        existing_release = json.loads(
            subprocess.check_output(
                ["gh", "release", "view", tag, "--json", "isDraft", *common], text=True
            )
        )
        if not existing_release["isDraft"]:
            return  # Idempotent: never mutate an already published release.
    subprocess.run(
        [
            "gh",
            "release",
            "upload",
            tag,
            str(output / "open_epaper_link.zip"),
            "--clobber",
            *common,
        ],
        check=True,
    )
    subprocess.run(
        ["gh", "release", "edit", tag, "--draft=false", "--latest", *common], check=True
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("prepare", "metadata", "package", "verify", "propose", "publish"),
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=Path("release-output"))
    parser.add_argument("--publish-current", action="store_true")
    parser.add_argument("--expected-base", default="")
    args = parser.parse_args()
    root, output = args.root.resolve(), args.output.resolve()
    if args.command == "prepare":
        prepare(root, output, args.publish_current)
    elif args.command == "metadata":
        metadata_check(root)
    elif args.command == "package":
        package(root, output)
    elif args.command == "verify":
        verify(root, output, args.expected_base)
    elif args.command == "propose":
        propose(root, output, args.expected_base)
    else:
        publish(root, output, args.expected_base)


if __name__ == "__main__":
    main()
