"""Offline release safety tests; never contact GitHub or Home Assistant."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "upstream_release", Path(__file__).parents[1] / "upstream_release.py"
)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class ReleaseSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        self.output = Path(self.temp.name) / "output"
        self.output.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Offline Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.write(
            release.MANIFEST,
            json.dumps(
                {
                    "domain": "open_epaper_link",
                    "config_flow": True,
                    "version": "4.0.4",
                    "requirements": ["test-lib==1.0"],
                }
            ),
        )
        self.write("custom_components/open_epaper_link/__init__.py", "# safe fixture\n")
        self.write(".github/workflows/test.yml", "# trusted workflow\n")
        self.write("scripts/sentinel.py", "# trusted script\n")
        self.commit("Initial fixture")
        self.upstream = self.git("rev-parse", "HEAD")
        manifest = json.loads((self.root / release.MANIFEST).read_text())
        manifest["version"] = "4.0.4.1"
        self.write(release.MANIFEST, json.dumps(manifest))
        self.write(release.STATE, json.dumps({"tag": "4.0.4", "sha": self.upstream}))
        self.commit("Pin official fixture")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root,
            text=True,
            stderr=None,
        ).strip()

    def write(self, name, text):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def candidate(self):
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/heads/oepl-candidate", head)
        self.git(
            "bundle",
            "create",
            str(self.output / "candidate.bundle"),
            "refs/heads/oepl-candidate",
        )
        (self.output / "metadata.json").write_text(
            json.dumps(
                {
                    "base": self.base,
                    "head": head,
                    "upstream": self.upstream,
                    "tag": "4.0.4",
                    "version": "4.0.4.1",
                }
            )
        )
        release.package(self.root, self.output)
        return head

    def mock_network(self, tag):
        """Redirect official tag fetches to the fixture repository."""
        original_git = release.git

        def local_git(root, *args):
            args = list(args)
            if args[:2] == ["fetch", "--no-tags"] and args[2].startswith(
                "https://github.com/"
            ):
                args[2] = str(self.root)
            return original_git(root, *args)

        self.addCleanup(patch.stopall)
        patch.object(release, "git", side_effect=local_git).start()
        patch.object(
            release.urllib.request,
            "urlopen",
            return_value=io.BytesIO(
                json.dumps(
                    {"tag_name": tag, "draft": False, "prerelease": False}
                ).encode()
            ),
        ).start()
        patch.object(
            release.os,
            "environ",
            {**os.environ, "GITHUB_OUTPUT": str(self.output / "github-output")},
        ).start()

    def future_upstream(self, *, conflict=False, dependencies=False):
        self.git("checkout", "-b", "official", self.upstream)
        manifest = json.loads((self.root / release.MANIFEST).read_text())
        manifest["version"] = "4.0.5"
        if dependencies:
            manifest["requirements"] = ["test-lib==2.0"]
        self.write(release.MANIFEST, json.dumps(manifest))
        self.write(".github/workflows/test.yml", "# unsafe inherited workflow\n")
        self.write(".github/workflows/new.yml", "# must never be adopted\n")
        self.write(
            "tests/test_injected.py", "raise RuntimeError('must never execute')\n"
        )
        self.write(".release-please-manifest.json", '{".": "4.0.5"}\n')
        target = "__init__.py" if conflict else "upstream.py"
        self.write(
            "custom_components/open_epaper_link/" + target, "# official change\n"
        )
        upstream = self.commit("Official 4.0.5")
        self.git("tag", "4.0.5")
        self.git("checkout", "main")
        manifest = json.loads((self.root / release.MANIFEST).read_text())
        manifest["documentation"] = "https://example.invalid/fork"
        self.write(release.MANIFEST, json.dumps(manifest))
        if conflict:
            self.write(
                "custom_components/open_epaper_link/__init__.py", "# fork change\n"
            )
        self.base = self.commit("Custom fork metadata")
        self.mock_network("4.0.5")
        return upstream

    def test_prepare_merges_version_conflict_and_keeps_fork_workflows(self):
        upstream = self.future_upstream()
        release.prepare(self.root, self.output, False)
        metadata = json.loads((self.output / "metadata.json").read_text())
        self.assertEqual(metadata["upstream"], upstream)
        self.assertEqual(metadata["version"], "4.0.5.1")
        self.assertEqual(
            (self.root / ".github/workflows/test.yml").read_text(),
            "# trusted workflow\n",
        )
        self.assertFalse((self.root / ".github/workflows/new.yml").exists())
        self.assertFalse((self.root / "tests/test_injected.py").exists())
        self.assertFalse((self.root / ".release-please-manifest.json").exists())
        manifest = json.loads((self.root / release.MANIFEST).read_text())
        self.assertEqual(manifest["documentation"], "https://example.invalid/fork")
        release.package(self.root, self.output)
        self.git("checkout", "--detach", self.base)
        release.verify(self.root, self.output, self.base)

    def test_prepare_refuses_custom_code_conflict(self):
        self.future_upstream(conflict=True)
        with self.assertRaisesRegex(SystemExit, "merge conflict"):
            release.prepare(self.root, self.output, False)
        self.assertFalse((self.output / "candidate.bundle").exists())

    def test_prepare_refuses_upstream_dependency_change(self):
        self.future_upstream(dependencies=True)
        with self.assertRaisesRegex(SystemExit, "requirements changed"):
            release.prepare(self.root, self.output, False)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_prepare_unchanged_release_is_noop(self):
        self.git("tag", "4.0.4", self.upstream)
        self.mock_network("4.0.4")
        release.prepare(self.root, self.output, False)
        self.assertEqual((self.output / "github-output").read_text(), "changed=false\n")

    def test_prepare_rejects_moved_upstream_tag(self):
        self.git("tag", "4.0.4", self.base)
        self.mock_network("4.0.4")
        with self.assertRaisesRegex(SystemExit, "tag moved"):
            release.prepare(self.root, self.output, False)

    def test_tag_must_match_official_manifest(self):
        self.git("tag", "4.0.6", self.upstream)
        self.mock_network("4.0.6")
        with self.assertRaisesRegex(SystemExit, "manifest version disagree"):
            release.prepare(self.root, self.output, False)

    def test_numeric_stable_tags_only(self):
        for value in ("4.0.4", "v4.0.4", "12.30.456"):
            self.assertEqual(release.validate_tag(value), value.removeprefix("v"))
        for value in ("4.0.4-rc1", "main", "4.0.4;echo BAD", "04.0.4", "4.0.4\n"):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                release.validate_tag(value)

    def test_unchanged_reviewed_current_candidate_verifies(self):
        self.candidate()
        release.verify(self.root, self.output, self.base)
        with zipfile.ZipFile(self.output / "open_epaper_link.zip") as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json", "__init__.py"})

    def test_integration_only_candidate_keeps_fork_history(self):
        self.write("custom_components/open_epaper_link/feature.py", "# fixture\n")
        head = self.commit("Add feature")
        self.candidate()
        self.git("checkout", "--detach", self.base)
        self.assertEqual(
            release.verify(self.root, self.output, self.base)["head"], head
        )

    def test_beta_cannot_enter_stable_publisher(self):
        self.candidate()
        path = self.output / "metadata.json"
        metadata = json.loads(path.read_text())
        metadata["version"] = "4.0.4.3b1"
        path.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(SystemExit, "Invalid fork release version"):
            release.verify(self.root, self.output, self.base)

    def test_wrong_trusted_base_rejected(self):
        self.candidate()
        with self.assertRaisesRegex(SystemExit, "trusted workflow base"):
            release.verify(self.root, self.output, "a" * 40)

    def test_checksum_tampering_rejected(self):
        self.candidate()
        with (self.output / "open_epaper_link.zip").open("ab") as archive:
            archive.write(b"tamper")
        with self.assertRaisesRegex(SystemExit, "checksum mismatch"):
            release.verify(self.root, self.output, self.base)

    def test_even_rehashed_archive_content_tampering_rejected(self):
        self.candidate()
        target = self.output / "open_epaper_link.zip"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("manifest.json", "tampered")
            archive.writestr("__init__.py", "tampered")
        metadata = json.loads((self.output / "metadata.json").read_text())
        metadata["zip_sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        (self.output / "metadata.json").write_text(json.dumps(metadata))
        with self.assertRaisesRegex(SystemExit, "differ from tested commit"):
            release.verify(self.root, self.output, self.base)

    def test_protected_changes_rejected(self):
        for path in (
            ".github/workflows/test.yml",
            "scripts/sentinel.py",
            "uv.lock",
            "pyproject.toml",
            "tests/test_multi_ap.py",
            ".gitattributes",
        ):
            with self.subTest(path=path):
                self.git("reset", "--hard", self.base)
                self.write(path, "# unreviewed change\n")
                head = self.commit("Unreviewed change")
                with self.assertRaisesRegex(SystemExit, "protected path"):
                    release.check_delta(self.root, self.base, head)

    def test_upstream_workflows_ignored_but_never_adopted(self):
        self.write(".github/workflows/test.yml", "# upstream workflow change\n")
        head = self.commit("Upstream workflow change")
        release.check_delta(self.root, self.base, head, upstream_diff=True)
        with self.assertRaisesRegex(SystemExit, "protected path"):
            release.check_delta(self.root, self.base, head, candidate=True)

    def test_dependency_changes_rejected(self):
        manifest = json.loads((self.root / release.MANIFEST).read_text())
        manifest["requirements"] = ["test-lib==2.0"]
        self.write(release.MANIFEST, json.dumps(manifest))
        head = self.commit("Dependency bump")
        with self.assertRaisesRegex(SystemExit, "requirements changed"):
            release.check_delta(self.root, self.base, head)

    def test_version_only_change_allowed(self):
        manifest = json.loads((self.root / release.MANIFEST).read_text())
        manifest["version"] = "4.0.5.1"
        self.write(release.MANIFEST, json.dumps(manifest))
        head = self.commit("Version bump")
        release.check_delta(self.root, self.base, head)

    def test_symlink_object_rejected_without_creating_symlink(self):
        oid = self.git(
            "hash-object", "-w", "--", "custom_components/open_epaper_link/__init__.py"
        )
        self.git(
            "update-index",
            "--add",
            "--cacheinfo",
            f"120000,{oid},custom_components/open_epaper_link/unsafe.py",
        )
        self.git("commit", "-m", "Unsafe mode")
        with self.assertRaisesRegex(SystemExit, "non-regular file"):
            release.check_delta(self.root, self.base, self.git("rev-parse", "HEAD"))

    def test_proposal_wrong_repository_rejected(self):
        with (
            patch.object(
                release.os,
                "environ",
                {**os.environ, "GITHUB_REPOSITORY": "someone/other"},
            ),
            self.assertRaisesRegex(SystemExit, "restricted"),
        ):
            release.propose(self.root, self.output, self.base)

    def test_proposal_race_does_not_push(self):
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value={}),
            patch.object(release, "git", return_value="b" * 40) as calls,
            self.assertRaisesRegex(SystemExit, "main moved"),
        ):
            release.propose(self.root, self.output, self.base)
        self.assertEqual(calls.call_count, 1)

    def test_existing_proposal_is_not_pushed_again(self):
        metadata = {"version": "4.0.5.1", "upstream": "a" * 40, "head": "c" * 40}
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(release, "git", return_value=self.base) as calls,
            patch.object(
                release.subprocess,
                "check_output",
                return_value="https://example.invalid/pull/1",
            ),
            patch.object(release.subprocess, "run") as commands,
        ):
            release.propose(self.root, self.output, self.base)
        self.assertEqual(calls.call_count, 1)
        commands.assert_not_called()

    def test_proposal_only_pushes_a_topic_and_opens_a_draft(self):
        metadata = {
            "version": "4.0.5.1",
            "upstream": "a" * 40,
            "head": "c" * 40,
            "tag": "4.0.5",
        }
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(release, "git", side_effect=[self.base, "", ""]) as calls,
            patch.object(release.subprocess, "check_output", return_value="") as query,
            patch.object(release.subprocess, "run") as commands,
        ):
            release.propose(self.root, self.output, self.base)
        push = calls.call_args_list[-1].args
        self.assertEqual(
            push[1:4],
            (
                "push",
                "origin",
                "c" * 40 + ":refs/heads/upstream-release/4.0.5.1-" + "a" * 12,
            ),
        )
        self.assertIn(
            "head=DrBlokmeister:upstream-release/4.0.5.1-" + "a" * 12,
            query.call_args.args[0],
        )
        command = commands.call_args.args[0]
        self.assertEqual(command[:3], ["gh", "pr", "create"])
        self.assertIn("--draft", command)
        self.assertNotIn("--force", push)
        self.assertNotIn("refs/heads/main", push)

    def test_proposal_retry_reuses_identical_pushed_content_without_rewriting(self):
        metadata = {
            "version": "4.0.5.1",
            "upstream": "a" * 40,
            "head": "c" * 40,
            "tag": "4.0.5",
        }
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(
                release,
                "git",
                side_effect=[self.base, "b" * 40, "", "b" * 40, "", "tree", "tree"],
            ) as calls,
            patch.object(release.subprocess, "check_output", return_value=""),
            patch.object(release.subprocess, "run") as commands,
        ):
            release.propose(self.root, self.output, self.base)
        self.assertFalse(any("push" in call.args for call in calls.call_args_list))
        self.assertEqual(commands.call_args.args[0][:3], ["gh", "pr", "create"])

    def test_proposal_retry_rejects_different_pushed_content(self):
        metadata = {
            "version": "4.0.5.1",
            "upstream": "a" * 40,
            "head": "c" * 40,
        }
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(
                release,
                "git",
                side_effect=[self.base, "b" * 40, "", "b" * 40, "", "old", "new"],
            ),
            patch.object(release.subprocess, "check_output", return_value=""),
            patch.object(release.subprocess, "run") as commands,
            self.assertRaisesRegex(SystemExit, "differs from tested"),
        ):
            release.propose(self.root, self.output, self.base)
        commands.assert_not_called()

    def test_publish_wrong_repository_rejected_without_network(self):
        with (
            patch.object(
                release.os,
                "environ",
                {**os.environ, "GITHUB_REPOSITORY": "someone/other"},
            ),
            self.assertRaisesRegex(SystemExit, "restricted"),
        ):
            release.publish(self.root, self.output, self.base)

    def test_main_race_rejected_without_push(self):
        metadata = {"head": "c" * 40, "version": "4.0.4.1"}
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(
                release, "git", side_effect=["b" * 40 + "\trefs/heads/main", ""]
            ) as calls,
        ):
            with self.assertRaisesRegex(SystemExit, "main moved"):
                release.publish(self.root, self.output, self.base)
            self.assertEqual(calls.call_count, 2)

    def test_atomic_publication_creates_draft_then_uploads_then_publishes(self):
        metadata = {
            "head": "c" * 40,
            "zip_sha256": "a" * 64,
            "version": "4.0.4.1",
            "tag": "4.0.4",
            "upstream": "a" * 40,
        }
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(release, "git", side_effect=[self.base, "", "", ""]) as calls,
            patch.object(
                release.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 1),
                    subprocess.CompletedProcess([], 0),
                    subprocess.CompletedProcess([], 0),
                    subprocess.CompletedProcess([], 0),
                ],
            ) as commands,
        ):
            release.publish(self.root, self.output, self.base)
        push = calls.call_args_list[-1].args
        self.assertIn("--atomic", push)
        self.assertNotIn("--force", push)
        self.assertIn("c" * 40 + ":refs/heads/main", push)
        self.assertIn("refs/tags/4.0.4.1", push)
        self.assertIn("--draft", commands.call_args_list[1].args[0])
        self.assertEqual(commands.call_args_list[2].args[0][2], "upload")
        self.assertIn("--draft=false", commands.call_args_list[3].args[0])

    def test_repeat_published_release_never_pushes_or_mutates_release(self):
        metadata = {
            "head": "c" * 40,
            "zip_sha256": "a" * 64,
            "version": "4.0.4.1",
            "tag": "4.0.4",
            "upstream": "a" * 40,
        }
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(
                release, "git", side_effect=["c" * 40, "c" * 40 + "\trefs/tags/4.0.4.1"]
            ) as calls,
            patch.object(
                release.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as commands,
            patch.object(
                release.subprocess, "check_output", return_value='{"isDraft": false}'
            ),
        ):
            release.publish(self.root, self.output, self.base)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(commands.call_count, 1)

    def test_draft_retry_uploads_then_publishes_without_rewriting_tag(self):
        metadata = {
            "head": "c" * 40,
            "zip_sha256": "a" * 64,
            "version": "4.0.4.1",
            "tag": "4.0.4",
            "upstream": "a" * 40,
        }
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(
                release, "git", side_effect=["c" * 40, "c" * 40 + "\trefs/tags/4.0.4.1"]
            ) as calls,
            patch.object(
                release.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as commands,
            patch.object(
                release.subprocess, "check_output", return_value='{"isDraft": true}'
            ),
        ):
            release.publish(self.root, self.output, self.base)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(commands.call_args_list[1].args[0][2], "upload")
        self.assertIn("--draft=false", commands.call_args_list[2].args[0])

    def test_existing_tag_at_other_commit_rejected(self):
        metadata = {"head": "c" * 40, "version": "4.0.4.1"}
        with (
            patch.object(
                release.os, "environ", {**os.environ, "GITHUB_REPOSITORY": release.FORK}
            ),
            patch.object(release, "verify", return_value=metadata),
            patch.object(
                release,
                "git",
                side_effect=[self.base, "a" * 40 + "\trefs/tags/4.0.4.1"],
            ),
            self.assertRaisesRegex(SystemExit, "another commit"),
        ):
            release.publish(self.root, self.output, self.base)


if __name__ == "__main__":
    unittest.main()
