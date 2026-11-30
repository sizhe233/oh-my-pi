#!/usr/bin/env python3
"""Exercise the sync importer against temporary Git repositories, without network."""
from __future__ import annotations

from contextlib import redirect_stdout
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("fork_sync_upstream", Path(__file__).with_name("fork-sync-upstream.py"))
SYNC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SYNC)


class SyncFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fork-sync-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original_cwd = Path.cwd()
        self.addCleanup(os.chdir, self.original_cwd)
        self.env = patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GITHUB_REPOSITORY": SYNC.DESTINATION, "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GH_SYNC_TOKEN": "fixture-token-not-a-secret",
            "RELEASE_TAG": "v1.1.0",
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.upstream = self.root / "upstream"
        self.upstream.mkdir()
        self.run_git(self.upstream, "init", "-b", "main")
        self.write(self.upstream, ".github/workflows/common.yml", "fork-safe workflow\n")
        self.write(self.upstream, ".github/workflows/removed.yml", "keep this fork workflow\n")
        self.write(self.upstream, "packages/coding-agent/package.json", '{"version":"1.0.0"}\n')
        self.write(self.upstream, "shared.txt", "base\n")
        self.write(self.upstream, "packages/coding-agent/test/tools/browser-fixture.test.ts", "base test\n")
        self.commit(self.upstream, "common ancestor")
        self.fork = self.root / "fork"
        self.run_git(self.root, "clone", str(self.upstream), str(self.fork))
        self.write(self.fork, ".github/workflows/common.yml", "reviewed fork workflow\n")
        self.write(self.fork, "fork.txt", "fork feature\n")
        self.base = self.commit(self.fork, "fork feature and workflow policy")
        self.remote = self.root / "destination.git"
        self.run_git(self.root, "clone", "--bare", str(self.fork), str(self.remote))
        self.write(self.upstream, ".github/workflows/common.yml", "upstream workflow changes\n")
        self.write(self.upstream, ".github/workflows/new.yml", "unreviewed upstream workflow\n")
        (self.upstream / ".github/workflows/removed.yml").unlink()
        self.write(self.upstream, "packages/coding-agent/package.json", '{"version":"1.1.0"}\n')
        self.write(self.upstream, "upstream.txt", "upstream feature\n")
        self.upstream_sha = self.commit(self.upstream, "stable upstream release")
        self.run_git(self.upstream, "tag", "-a", "v1.1.0", "-m", "official stable release")
        self.tag_sha = self.run_git(self.upstream, "rev-parse", "v1.1.0").stdout.strip()
        self.release = {
            "tag_name": "v1.1.0", "draft": False, "prerelease": False,
            "html_url": "https://github.com/can1357/oh-my-pi/releases/tag/v1.1.0",
            "id": 42, "published_at": "2026-10-01T00:00:00Z",
        }
        self.calls = []
        self.api_calls = []
        self.checkout()
        self.original_git = SYNC.git
        self.git_patch = patch.object(SYNC, "git", side_effect=self.route_git)
        self.git_patch.start()
        self.addCleanup(self.git_patch.stop)
        self.api_patch = patch.object(SYNC, "api", side_effect=self.api)
        self.api_patch.start()
        self.addCleanup(self.api_patch.stop)

    def run_git(self, cwd, *args, check=True):
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd,
                              text=True, capture_output=True, check=check)

    def write(self, repo, path, contents):
        destination = repo / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(contents, encoding="utf-8")

    def commit(self, repo, message):
        self.run_git(repo, "add", "--all")
        self.run_git(repo, "commit", "-m", message)
        return self.run_git(repo, "rev-parse", "HEAD").stdout.strip()

    def checkout(self):
        work = self.root / f"work-{len(list(self.root.glob('work-*')))}"
        self.run_git(self.root, "clone", str(self.remote), str(work))
        self.work = work
        os.chdir(work)
        os.environ["GITHUB_SHA"] = self.run_git(work, "rev-parse", "HEAD").stdout.strip()

    def route_git(self, *args, check=True, env=None):
        self.calls.append((args, env))
        replacements = {
            f"https://github.com/{SYNC.UPSTREAM}.git": str(self.upstream),
            f"https://github.com/{SYNC.DESTINATION}.git": str(self.remote),
        }
        return self.original_git(*(replacements.get(arg, arg) for arg in args), check=check, env=env)

    def api(self, path):
        self.api_calls.append(path)
        if path in ("releases/latest", "releases/tags/v1.1.0"):
            return self.release
        if path == "git/ref/tags/v1.1.0":
            return {"object": {"type": "tag", "sha": self.tag_sha}}
        if path == f"git/tags/{self.tag_sha}":
            return {"object": {"type": "commit", "sha": self.upstream_sha}}
        raise AssertionError(f"Unexpected API request: {path}")

    def invoke(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            SYNC.main()
        return dict(line.split("=", 1) for line in stream.getvalue().splitlines())

    def remote_refs(self):
        return self.run_git(self.remote, "show-ref").stdout

    def assert_no_push(self):
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))
        self.assertEqual(self.run_git(self.remote, "rev-parse", "main").stdout.strip(), self.base)
        self.assertNotIn("refs/heads/sync/", self.remote_refs())

    def reviewed_conflict(self):
        """Prepare different fork/upstream edits and review a combined UTF-8 result."""
        self.write(self.work, "shared.txt", "fork change\n")
        self.base = self.commit(self.work, "fork shared change")
        self.write(self.upstream, "shared.txt", "upstream change\n")
        self.upstream_sha = self.commit(self.upstream, "upstream shared change")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        self.run_git(self.work, "fetch", str(self.upstream), self.upstream_sha)
        merge_base = self.run_git(self.work, "merge-base", self.base, self.upstream_sha).stdout.strip()
        content = "reviewed fork + upstream change, café\r\n"
        self.review_path = f"{SYNC.RESOLUTIONS}/v1.1.0.json"
        self.review = {
            "schemaVersion": 1, "releaseTag": "v1.1.0", "upstreamSha": self.upstream_sha,
            "mergeBaseSha": merge_base,
            "resolutions": [{
                "path": "shared.txt",
                "mergeBaseBlob": self.run_git(self.work, "rev-parse", f"{merge_base}:shared.txt").stdout.strip(),
                "forkBlob": self.run_git(self.work, "rev-parse", f"{self.base}:shared.txt").stdout.strip(),
                "upstreamBlob": self.run_git(self.work, "rev-parse", f"{self.upstream_sha}:shared.txt").stdout.strip(),
                "content": content, "resolvedSha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            }],
        }
        self.save_review()

    def save_review(self):
        self.write(self.work, self.review_path, json.dumps(self.review, indent=2) + "\n")
        self.publish_fixture_main()

    def publish_fixture_main(self):
        self.base = self.commit(self.work, "review exact conflict inputs and result")
        self.run_git(self.work, "push", "origin", "main")
        os.environ["GITHUB_SHA"] = self.base

    def v19_conflict_fixture(self):
        """Construct real three-stage preserved-mode and two-stage deletion conflicts."""
        exe = SYNC.V19_EXECUTABLE
        removed = sorted(SYNC.V19_DELETIONS)
        for path in (exe, *removed):
            self.write(self.work, path, "ancestor\n")
        (self.work / exe).chmod(0o755)
        ancestor = self.commit(self.work, "v19 fixture ancestor")
        for path in (exe, *removed):
            self.write(self.work, path, "fork\n")
        fork = self.commit(self.work, "v19 fixture fork")
        self.run_git(self.work, "switch", "--detach", ancestor)
        self.write(self.work, exe, "upstream\n")
        for path in removed:
            (self.work / path).unlink()
        upstream = self.commit(self.work, "v19 fixture upstream")
        self.run_git(self.work, "switch", "--detach", fork)
        binding = patch.object(SYNC, "V19_RESOLUTION_RELEASE", ("v19.0.1", upstream))
        binding.start()
        self.addCleanup(binding.stop)
        content = "reviewed executable\n"
        manifest = {
            "schemaVersion": 1, "releaseTag": "v19.0.1",
            "upstreamSha": upstream, "mergeBaseSha": ancestor, "resolutions": [],
        }
        for path in (exe, *removed):
            is_exe = path == exe
            manifest["resolutions"].append({
                "path": path,
                "mergeBaseBlob": self.run_git(self.work, "rev-parse", f"{ancestor}:{path}").stdout.strip(),
                "forkBlob": self.run_git(self.work, "rev-parse", f"{fork}:{path}").stdout.strip(),
                "upstreamBlob": self.run_git(self.work, "rev-parse", f"{upstream}:{path}").stdout.strip() if is_exe else None,
                "content": content if is_exe else None,
                "resolvedSha256": hashlib.sha256(content.encode()).hexdigest() if is_exe else None,
            })
        return exe, removed, ancestor, upstream, manifest

    def test_v19_only_accepts_sort_rename_from_literal_old_parent_paths(self):
        old, new = SYNC.V19_SORT_RENAME
        context = "".join(f"unique preserved sort fixture line {i}\n" for i in range(20))
        self.write(self.work, old, context + "ancestor\n")
        ancestor = self.commit(self.work, "sort fixture ancestor")
        self.write(self.work, old, context + "fork\n")
        fork = self.commit(self.work, "sort fixture fork")
        self.run_git(self.work, "switch", "--detach", ancestor)
        (self.work / old).unlink()
        self.write(self.work, new, context + "upstream\n")
        upstream = self.commit(self.work, "sort fixture upstream rename")
        self.run_git(self.work, "switch", "--detach", fork)
        content = context + "reviewed resolution\n"
        entry = {
            "path": new,
            "mergeBaseBlob": self.run_git(self.work, "rev-parse", f"{ancestor}:{old}").stdout.strip(),
            "forkBlob": self.run_git(self.work, "rev-parse", f"{fork}:{old}").stdout.strip(),
            "upstreamBlob": self.run_git(self.work, "rev-parse", f"{upstream}:{new}").stdout.strip(),
            "content": content, "resolvedSha256": hashlib.sha256(content.encode()).hexdigest(),
        }
        data = {"schemaVersion": 1, "releaseTag": "v19.0.1", "upstreamSha": upstream,
                "mergeBaseSha": ancestor, "resolutions": [entry]}
        self.write(self.work, f"{SYNC.RESOLUTIONS}/v19.0.1.json", json.dumps(data))
        base = self.commit(self.work, "review exact renamed conflict")
        with self.assertRaisesRegex(ValueError, "input pin mismatch"):
            SYNC.load_resolutions(base, upstream, ancestor, "v19.0.1")
        with patch.object(SYNC, "V19_RESOLUTION_RELEASE", ("v19.0.1", upstream)):
            self.assertIsNotNone(SYNC.load_resolutions(base, upstream, ancestor, "v19.0.1"))
            self.write(self.work, new, context + "fork\n")
            ambiguous = self.commit(self.work, "incorrectly retain both literal names on fork")
            with self.assertRaisesRegex(ValueError, "input pin mismatch"):
                SYNC.load_resolutions(ambiguous, upstream, ancestor, "v19.0.1")
            candidate = SYNC.prepare_merge(base, upstream, {**self.release, "tag_name": "v19.0.1"},
                                           f"sync/upstream-v19.0.1-{base}")
            self.assertEqual(self.run_git(self.work, "show", f"{candidate}:{new}").stdout, content)
            self.assertFalse((self.work / old).exists())
            self.assert_no_push()

    def test_v19_resolves_exact_executable_and_deleted_paths(self):
        exe, removed, _, upstream, manifest = self.v19_conflict_fixture()
        self.write(self.work, f"{SYNC.RESOLUTIONS}/v19.0.1.json", json.dumps(manifest))
        base = self.commit(self.work, "review pinned unusual conflict shapes")
        release = {**self.release, "tag_name": "v19.0.1"}
        branch = f"sync/upstream-v19.0.1-{base}"
        first = SYNC.prepare_merge(base, upstream, release, branch)
        self.assertEqual(self.run_git(self.work, "show", f"{first}:{exe}").stdout, manifest["resolutions"][0]["content"])
        self.assertTrue(self.run_git(self.work, "ls-tree", first, "--", exe).stdout.startswith("100755 blob "))
        self.assertEqual(self.run_git(self.work, "ls-tree", first, "--", *removed).stdout, "")
        self.assertEqual(self.run_git(self.work, "rev-list", "--parents", "-n", "1", first).stdout.split()[1:], [base, upstream])
        self.run_git(self.work, "switch", "--detach", base)
        self.run_git(self.work, "branch", "-D", branch)
        second = SYNC.prepare_merge(base, upstream, release, branch)
        self.assertEqual(self.run_git(self.work, "diff", "--name-only", first, second).stdout, "")
        self.assertEqual(self.run_git(self.work, "diff", "--name-only", base, first, "--", SYNC.WORKFLOWS).stdout, "")

    def test_v19_deletion_rejects_nonnull_output_and_wrong_binding(self):
        _, _, ancestor, upstream, manifest = self.v19_conflict_fixture()
        manifest["resolutions"][-1]["content"] = "not a deletion"
        self.write(self.work, f"{SYNC.RESOLUTIONS}/v19.0.1.json", json.dumps(manifest))
        base = self.commit(self.work, "fixture unauthorized replacement")
        with self.assertRaisesRegex(ValueError, "cannot write replacement bytes"):
            SYNC.load_resolutions(base, upstream, ancestor, "v19.0.1")
        with patch.object(SYNC, "V19_RESOLUTION_RELEASE", ("v19.0.1", "a" * 40)):
            with self.assertRaisesRegex(ValueError, "100644"):
                SYNC.load_resolutions(base, upstream, ancestor, "v19.0.1")

    def test_v193_special_paths_do_not_extend_to_other_versions_or_paths(self):
        tag, upstream = SYNC.V193_RESOLUTION_RELEASE
        identity = {"releaseTag": tag, "upstreamSha": upstream}
        absent = {"1": "100644", "2": "100644"}, None
        ordinary = dict.fromkeys(SYNC.RESOLUTION_STAGES, "100644"), "100644"
        executable = dict.fromkeys(SYNC.RESOLUTION_STAGES, "100755"), "100755"
        for path in SYNC.V193_DELETIONS:
            with self.subTest(path=path):
                self.assertEqual(SYNC.resolution_layout(identity, path), absent)
                self.assertEqual(SYNC.resolution_layout({**identity, "upstreamSha": "0" * 40}, path), ordinary)
                self.assertEqual(SYNC.resolution_layout({**identity, "releaseTag": "v19.3.1"}, path), ordinary)
        self.assertEqual(SYNC.resolution_layout(identity, SYNC.V19_EXECUTABLE), executable)
        self.assertEqual(
            SYNC.resolution_layout(identity, SYNC.V193_MANIFEST_REFERENCE),
            ({"1": "100644", "2": "100644"}, "100644"),
        )
        self.assertEqual(
            SYNC.resolution_layout({**identity, "releaseTag": "v19.3.1"}, SYNC.V193_MANIFEST_REFERENCE),
            ordinary,
        )
        self.assertEqual(SYNC.resolution_layout(identity, "scripts/example.ts"), ordinary)
        for path in SYNC.V19_DELETIONS:
            self.assertEqual(SYNC.resolution_layout(identity, path), ordinary)

    def test_reviewed_conflict_preserves_exact_bytes_history_and_replays_deterministically(self):
        """Reviewed combined bytes are published with audit provenance and reproduce on retries."""
        self.reviewed_conflict()
        self.write(self.work, ".gitattributes", "shared.txt text eol=lf\n")
        self.publish_fixture_main()
        os.environ["GITHUB_STEP_SUMMARY"] = str(self.root / "summary.md")
        output = self.invoke()
        candidate = output["candidate_sha"]
        entry = self.review["resolutions"][0]
        self.assertEqual((self.work / "shared.txt").read_bytes(), entry["content"].encode("utf-8"))
        content = subprocess.run(["git", "show", f"{candidate}:shared.txt"], cwd=self.work,
                                 capture_output=True, check=True).stdout
        self.assertEqual(hashlib.sha256(content).hexdigest(), entry["resolvedSha256"])
        self.assertEqual(self.run_git(self.work, "show", "-s", "--format=%P", candidate).stdout.strip().split(),
                         [self.base, self.upstream_sha])
        self.assertEqual(self.run_git(self.work, "diff", "--name-only", self.base, candidate, "--", SYNC.WORKFLOWS).stdout, "")
        manifest = json.loads(self.run_git(self.work, "show", f"{candidate}:{SYNC.MANIFEST}").stdout)
        source_blob = self.run_git(self.work, "rev-parse", f"{self.base}:{self.review_path}").stdout.strip()
        self.assertEqual(manifest["reviewedConflictResolutions"], {
            "path": self.review_path, "blob": source_blob, "resolvedPaths": ["shared.txt"], "postMergeTestPaths": [],
        })
        summary = (self.root / "summary.md").read_text()
        self.assertIn(source_blob, summary)
        self.assertIn("shared.txt", summary)
        self.checkout()
        self.calls.clear()
        self.assertEqual(self.invoke()["candidate_sha"], candidate)
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))

    def test_reviewed_conflict_rejects_changed_fork_input_without_publishing(self):
        """A later fork edit cannot be overwritten by an older reviewed resolution."""
        self.reviewed_conflict()
        self.write(self.work, "shared.txt", "new unreviewed fork change\n")
        self.publish_fixture_main()
        with self.assertRaisesRegex(ValueError, "input pin mismatch"):
            self.invoke()
        self.assert_no_push()
        self.assertEqual((self.work / "shared.txt").read_text(), "new unreviewed fork change\n")

    def test_reviewed_conflict_rejects_altered_release_and_merge_base_pins(self):
        """Approval for one release or ancestor cannot be reused against another."""
        self.reviewed_conflict()
        for field in ("releaseTag", "upstreamSha", "mergeBaseSha"):
            with self.subTest(field=field):
                original = self.review[field]
                self.review[field] = "v9.9.9" if field == "releaseTag" else "0" * 40
                self.save_review()
                with self.assertRaisesRegex(ValueError, "release or merge-base pin mismatch"):
                    self.invoke()
                self.assert_no_push()
                self.review[field] = original

    def test_reviewed_conflict_rejects_altered_input_pins_and_output_hash(self):
        """Input blob identity and reviewed output bytes are both mandatory before writing."""
        self.reviewed_conflict()
        entry = self.review["resolutions"][0]
        for field in ("mergeBaseBlob", "forkBlob", "upstreamBlob", "resolvedSha256"):
            with self.subTest(field=field):
                original = entry[field]
                entry[field] = "0" * (64 if field == "resolvedSha256" else 40)
                self.save_review()
                with self.assertRaisesRegex(ValueError, "pin mismatch|hash mismatch"):
                    self.invoke()
                self.assert_no_push()
                entry[field] = original

    def test_reviewed_conflict_rejects_extra_conflicts_and_aborts(self):
        """An unreviewed application conflict stops the whole merge, including reviewed paths."""
        self.reviewed_conflict()
        self.write(self.work, "extra.txt", "fork extra\n")
        self.publish_fixture_main()
        self.write(self.upstream, "extra.txt", "upstream extra\n")
        self.upstream_sha = self.commit(self.upstream, "additional conflicting file")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        self.review["upstreamSha"] = self.upstream_sha
        self.save_review()
        with self.assertRaisesRegex(RuntimeError, "conflict set mismatch"):
            self.invoke()
        self.assert_no_push()
        self.assertFalse((self.work / ".git/MERGE_HEAD").exists())
        self.assertEqual((self.work / "shared.txt").read_text(), "fork change\n")

    def test_reviewed_conflict_rejects_missing_conflicts(self):
        """A resolution whose target no longer conflicts cannot overwrite an ordinary merge."""
        self.reviewed_conflict()
        self.write(self.upstream, "shared.txt", "fork change\n")
        self.upstream_sha = self.commit(self.upstream, "upstream independently agrees with fork")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        self.review["upstreamSha"] = self.upstream_sha
        self.review["resolutions"][0]["upstreamBlob"] = self.review["resolutions"][0]["forkBlob"]
        self.save_review()
        with self.assertRaisesRegex(RuntimeError, "conflict set mismatch"):
            self.invoke()
        self.assert_no_push()
        self.assertFalse((self.work / ".git/MERGE_HEAD").exists())

    def test_resolution_data_is_read_from_trusted_base_not_imported_tree(self):
        """Upstream cannot replace trusted review contents during the merge."""
        self.reviewed_conflict()
        self.write(self.upstream, self.review_path, '{"unreviewed":"replacement"}\n')
        self.upstream_sha = self.commit(self.upstream, "upstream attempts to replace review data")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        self.review["upstreamSha"] = self.upstream_sha
        self.save_review()
        with self.assertRaisesRegex(RuntimeError, "conflict set mismatch"):
            self.invoke()
        self.assert_no_push()
        self.assertEqual(json.loads((self.work / self.review_path).read_text()), self.review)

    def test_upstream_only_resolution_data_cannot_authorize_conflicts(self):
        """A resolution introduced by upstream has no authority in the write-capable importer."""
        self.reviewed_conflict()
        self.write(self.upstream, self.review_path, json.dumps(self.review))
        self.upstream_sha = self.commit(self.upstream, "upstream-only review data")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        (self.work / self.review_path).unlink()
        self.publish_fixture_main()
        with self.assertRaisesRegex(RuntimeError, "Manual conflict resolution required"):
            self.invoke()
        self.assert_no_push()

    def test_reviewed_resolution_rejects_unsafe_and_reserved_paths(self):
        """Review data cannot write outside the checkout or authorize workflow/policy changes."""
        self.reviewed_conflict()
        entry = self.review["resolutions"][0]
        for path in ("../escape", "/tmp/escape", "packages/./escape", "packages//escape", "packages\\escape", ".git/config", SYNC.WORKFLOWS + "/ci.yml", SYNC.MANIFEST, self.review_path):
            with self.subTest(path=path):
                entry["path"] = path
                self.save_review()
                with self.assertRaisesRegex(ValueError, "Unsafe reviewed resolution path"):
                    self.invoke()
                self.assert_no_push()

    def test_reviewed_resolution_rejects_executable_and_symlink_input_modes(self):
        """Matching content hashes cannot authorize executable or symlink conflict targets."""
        self.reviewed_conflict()
        (self.work / "shared.txt").chmod(0o755)
        self.publish_fixture_main()
        with self.assertRaisesRegex(ValueError, "regular 100644 blob"):
            self.invoke()
        self.assert_no_push()
        (self.work / "shared.txt").unlink()
        target = self.root / "must-not-overwrite.txt"
        target.write_text("untouched\n")
        (self.work / "shared.txt").symlink_to(target)
        self.publish_fixture_main()
        with self.assertRaisesRegex(ValueError, "regular 100644 blob"):
            self.invoke()
        self.assert_no_push()
        self.assertEqual(target.read_text(), "untouched\n")

    def test_reviewed_resolution_rejects_duplicate_paths_and_unknown_fields(self):
        """An ambiguous target or non-schema directive cannot expand a reviewed operation."""
        self.reviewed_conflict()
        self.review["resolutions"].append(dict(self.review["resolutions"][0]))
        self.save_review()
        with self.assertRaisesRegex(ValueError, "Duplicate reviewed resolution path"):
            self.invoke()
        self.assert_no_push()
        self.review["resolutions"].pop()
        self.review["resolutions"][0]["command"] = "do not execute"
        self.save_review()
        with self.assertRaisesRegex(ValueError, "Invalid reviewed resolution entry"):
            self.invoke()
        self.assert_no_push()

    def test_reviewed_resolution_checks_checkout_symlinks_after_merge(self):
        """Even matching regular Git blobs never authorize following a checkout symlink."""
        self.reviewed_conflict()
        target = self.root / "must-not-overwrite.txt"
        target.write_text("untouched\n")

        def replace_checkout(*args, check=True, env=None):
            result = self.route_git(*args, check=check, env=env)
            if "merge" in args and "--no-commit" in args:
                (self.work / "shared.txt").unlink()
                (self.work / "shared.txt").symlink_to(target)
            return result

        with patch.object(SYNC, "git", side_effect=replace_checkout):
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                self.invoke()
        self.assertEqual(target.read_text(), "untouched\n")
        self.assert_no_push()
        self.assertFalse((self.work / ".git/MERGE_HEAD").exists())

    def test_reviewed_resolution_data_must_be_regular_nonexecutable_blob(self):
        """A review file itself cannot be executable or a symlink to another source."""
        self.reviewed_conflict()
        (self.work / self.review_path).chmod(0o755)
        self.publish_fixture_main()
        with self.assertRaisesRegex(ValueError, "regular 100644 blob"):
            self.invoke()
        self.assert_no_push()
        (self.work / self.review_path).unlink()
        (self.work / self.review_path).symlink_to(self.root / "outside-review.json")
        self.publish_fixture_main()
        with self.assertRaisesRegex(ValueError, "regular 100644 blob"):
            self.invoke()
        self.assert_no_push()

    def reviewed_post_merge_tests(self):
        self.reviewed_conflict()
        paths = ["packages/coding-agent/test/tools/browser-fixture.test.ts",
                 "packages/coding-agent/test/tools/browser-added.test.ts"]
        for path in paths:
            self.write(self.upstream, path, "upstream regression test\n")
        self.upstream_sha = self.commit(self.upstream, "upstream browser test changes")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        self.review["upstreamSha"] = self.upstream_sha
        self.review["postMergeTests"] = []
        for path in paths:
            content = "upstream regression test\nreviewed fork regression test\n"
            self.review["postMergeTests"].append({
                "path": path,
                "mergedBlob": self.run_git(self.upstream, "rev-parse", f"HEAD:{path}").stdout.strip(),
                "content": content,
                "resolvedSha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            })
        self.save_review()

    def test_reviewed_post_merge_tests_preserve_pinned_automatic_merge_and_replay(self):
        """Reviewed regression coverage may extend exact cleanly merged browser tests."""
        self.reviewed_post_merge_tests()
        os.environ["GITHUB_STEP_SUMMARY"] = str(self.root / "summary.md")
        candidate = self.invoke()["candidate_sha"]
        manifest = json.loads(self.run_git(self.work, "show", f"{candidate}:{SYNC.MANIFEST}").stdout)
        self.assertEqual(manifest["reviewedConflictResolutions"]["postMergeTestPaths"],
                         sorted(entry["path"] for entry in self.review["postMergeTests"]))
        self.assertEqual(manifest["reviewedConflictResolutions"]["resolvedPaths"], ["shared.txt"])
        summary = (self.root / "summary.md").read_text()
        for entry in self.review["postMergeTests"]:
            self.assertEqual(self.run_git(self.work, "show", f"{candidate}:{entry['path']}").stdout, entry["content"])
            self.assertIn(entry["path"], summary)
        self.checkout()
        self.calls.clear()
        self.assertEqual(self.invoke()["candidate_sha"], candidate)
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))

    def test_reviewed_post_merge_tests_reject_changed_staged_blob_before_any_write(self):
        """Test approval for different automatic merge bytes aborts every reviewed write."""
        self.reviewed_post_merge_tests()
        self.review["postMergeTests"][0]["mergedBlob"] = "0" * 40
        self.save_review()
        with self.assertRaisesRegex(RuntimeError, "staged blob or mode mismatch"):
            self.invoke()
        self.assert_no_push()
        self.assertFalse((self.work / ".git/MERGE_HEAD").exists())
        self.assertEqual((self.work / "shared.txt").read_text(), "fork change\n")

    def test_reviewed_post_merge_tests_reject_unrelated_paths_and_duplicate_targets(self):
        """The post-merge exception cannot edit production code or duplicate a test target."""
        self.reviewed_post_merge_tests()
        entry = self.review["postMergeTests"][0]
        original_path = entry["path"]
        entry["path"] = "packages/coding-agent/src/tools/browser/browser-fixture.test.ts"
        self.save_review()
        with self.assertRaisesRegex(ValueError, "post-merge test path"):
            self.invoke()
        self.assert_no_push()
        entry["path"] = original_path
        self.review["postMergeTests"].append(dict(entry))
        self.save_review()
        with self.assertRaisesRegex(ValueError, "post-merge test path"):
            self.invoke()
        self.assert_no_push()

    def test_reviewed_post_merge_tests_reject_executable_mode_and_changed_output(self):
        """Post-merge test edits require both regular stage-zero mode and exact reviewed output."""
        self.reviewed_post_merge_tests()
        entry = self.review["postMergeTests"][0]
        original_content = entry["content"]
        entry["content"] = "unreviewed replacement\n"
        self.save_review()
        with self.assertRaisesRegex(ValueError, "content hash mismatch"):
            self.invoke()
        self.assert_no_push()
        entry["content"] = original_content
        (self.upstream / entry["path"]).chmod(0o755)
        self.upstream_sha = self.commit(self.upstream, "upstream executable mode")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        self.review["upstreamSha"] = self.upstream_sha
        self.save_review()
        with self.assertRaisesRegex(RuntimeError, "staged blob or mode mismatch"):
            self.invoke()
        self.assert_no_push()

    def test_fork_deleted_upstream_modified_workflow_stays_deleted(self):
        # Mirrors v18.16.0 bun-cache-warm.yml: delete/modify is unmerged
        # without a stage-2 entry, which git restore cannot remove directly.
        (self.work / ".github/workflows/common.yml").unlink()
        self.publish_fixture_main()
        outputs = self.invoke()
        candidate = outputs["candidate_sha"]
        self.assertEqual(self.run_git(self.work, "diff", "--name-only", self.base, candidate,
                                      "--", ".github/workflows").stdout, "")
        self.assertNotEqual(self.run_git(self.work, "cat-file", "-e",
                            f"{candidate}:.github/workflows/common.yml", check=False).returncode, 0)

    def test_merge_preserves_history_fork_files_workflow_boundary_and_scoped_push(self):
        """Consumers get the exact two-parent source merge, without enabling upstream CI."""
        os.environ["SYNC_BRANCH"] = "main"
        before = self.remote_refs()
        output = self.invoke()
        candidate = output["candidate_sha"]
        branch = f"sync/upstream-v1.1.0-{self.base}"
        self.assertEqual(output["changed"], "true")
        self.assertEqual(output["sync_branch"], branch)
        self.assertEqual(self.run_git(self.remote, "show", "-s", "--format=%P", candidate).stdout.strip().split(),
                         [self.base, self.upstream_sha])
        self.assertEqual(self.run_git(self.remote, "show", f"{candidate}:fork.txt").stdout, "fork feature\n")
        self.assertEqual(self.run_git(self.remote, "show", f"{candidate}:upstream.txt").stdout, "upstream feature\n")
        self.assertEqual(self.run_git(self.remote, "diff", "--name-only", self.base, candidate, "--", SYNC.WORKFLOWS).stdout, "")
        manifest = json.loads(self.run_git(self.remote, "show", f"{candidate}:{SYNC.MANIFEST}").stdout)
        self.assertEqual(manifest["baseSha"], self.base)
        self.assertEqual(manifest["branch"], branch)
        self.assertEqual(manifest["upstreamSha"], self.upstream_sha)
        self.assertEqual(set(manifest["upstreamWorkflowChanges"]), {
            "M\t.github/workflows/common.yml", "A\t.github/workflows/new.yml", "D\t.github/workflows/removed.yml"})
        self.assertEqual(self.run_git(self.remote, "rev-parse", "main").stdout.strip(), self.base)
        self.assertEqual(self.run_git(self.remote, "rev-parse", branch).stdout.strip(), candidate)
        self.assertEqual(set(self.remote_refs().splitlines()) - set(before.splitlines()),
                         {f"{candidate} refs/heads/{branch}"})
        self.assertNotIn("refs/tags/", self.remote_refs())
        pushes = [(args, env) for args, env in self.calls if args[0] == "push"]
        self.assertEqual(len(pushes), 1)
        args, environment = pushes[0]
        self.assertEqual(args, ("push", f"https://github.com/{SYNC.DESTINATION}.git", f"{candidate}:refs/heads/{branch}"))
        self.assertEqual(environment["GIT_CONFIG_KEY_0"], f"http.https://github.com/{SYNC.DESTINATION}.git.extraheader")
        self.assertFalse(any(env is not None for command, env in self.calls if command[0] != "push"))

    def test_manual_retry_reuses_exact_candidate(self):
        """Manual retries preserve the published SHA without pushing another commit."""
        original = self.invoke()["candidate_sha"]
        self.checkout()
        self.calls.clear()
        retried = self.invoke()
        self.assertEqual(retried["candidate_sha"], original)
        self.assertEqual(retried["changed"], "true")
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))

    def test_import_refuses_schedule_and_push_before_git_or_api(self):
        for event in ("schedule", "push"):
            with self.subTest(event=event), patch.dict(os.environ, GITHUB_EVENT_NAME=event):
                with self.assertRaisesRegex(RuntimeError, "Only a manual workflow dispatch"):
                    self.invoke()
        self.assertFalse(self.calls)
        self.assertFalse(self.api_calls)

    def test_import_refuses_missing_or_blank_tag_before_git_or_api(self):
        os.environ.pop("RELEASE_TAG")
        with self.assertRaisesRegex(ValueError, "pinned tag is required"):
            self.invoke()
        for tag in ("", " ", "v1.1.0-beta.1"):
            with self.subTest(tag=tag), patch.dict(os.environ, RELEASE_TAG=tag):
                with self.assertRaisesRegex(ValueError, "pinned tag is required"):
                    self.invoke()
        self.assertFalse(self.calls)
        self.assertFalse(self.api_calls)

    def test_discovery_reports_newer_and_current_without_git(self):
        before = self.remote_refs()
        summary = self.root / "summary.md"
        for tag, sha, expected in (
            ("v1.0.0", self.base, "New stable release available"),
            ("v1.1.0", self.upstream_sha, "No newer stable release"),
        ):
            self.write(self.work, SYNC.MANIFEST, json.dumps({
                "upstreamRepository": SYNC.UPSTREAM, "releaseTag": tag, "upstreamSha": sha,
            }))
            with patch.dict(os.environ, GITHUB_EVENT_NAME="schedule", GITHUB_STEP_SUMMARY=str(summary)):
                stream = io.StringIO()
                with redirect_stdout(stream):
                    SYNC.discover()
            self.assertIn(expected, stream.getvalue())
            self.assertIn(expected, summary.read_text())
        self.assertFalse(self.calls)
        self.assertEqual(self.remote_refs(), before)
        self.assertEqual(self.api_calls.count("releases/latest"), 2)

    def test_discovery_does_not_hide_release_lookup_failure(self):
        self.write(self.work, SYNC.MANIFEST, json.dumps({
            "upstreamRepository": SYNC.UPSTREAM, "releaseTag": "v1.0.0", "upstreamSha": self.base,
        }))
        with patch.object(SYNC, "api", side_effect=OSError("fixture upstream unavailable")):
            with self.assertRaisesRegex(OSError, "upstream unavailable"):
                SYNC.discover()
        self.assertFalse(self.calls)

    def test_new_trusted_base_uses_new_branch_without_rewriting_old_candidates(self):
        """A reviewed main change can import the same release while prior candidate refs stay intact."""
        original = self.invoke()
        legacy_branch = "sync/upstream-v1.1.0"
        self.run_git(self.remote, "update-ref", f"refs/heads/{legacy_branch}", original["candidate_sha"])
        self.checkout()
        self.write(self.work, ".github/workflows/acceptance.yml", "new reviewed acceptance workflow\n")
        self.publish_fixture_main()
        before = self.remote_refs()
        self.calls.clear()
        output = self.invoke()
        branch = f"sync/upstream-v1.1.0-{self.base}"
        candidate = output["candidate_sha"]
        self.assertNotEqual(output["sync_branch"], original["sync_branch"])
        self.assertEqual(output["sync_branch"], branch)
        self.assertEqual(self.run_git(self.remote, "show", "-s", "--format=%P", candidate).stdout.strip().split(),
                         [self.base, self.upstream_sha])
        self.assertEqual(self.run_git(self.remote, "show", f"{candidate}:.github/workflows/acceptance.yml").stdout,
                         "new reviewed acceptance workflow\n")
        self.assertEqual(set(self.remote_refs().splitlines()),
                         set(before.splitlines()) | {f"{candidate} refs/heads/{branch}"})
        pushes = [args for args, _ in self.calls if args[0] == "push"]
        self.assertEqual(pushes, [("push", f"https://github.com/{SYNC.DESTINATION}.git",
                                  f"{candidate}:refs/heads/{branch}")])

    def test_existing_candidate_from_another_base_is_rejected_without_writes(self):
        """Putting an older candidate under a new base's name cannot omit the reviewed main change."""
        original = self.invoke()["candidate_sha"]
        self.checkout()
        self.write(self.work, "later.txt", "new reviewed main change\n")
        self.publish_fixture_main()
        branch = f"sync/upstream-v1.1.0-{self.base}"
        self.run_git(self.remote, "update-ref", f"refs/heads/{branch}", original)
        before = self.remote_refs()
        self.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "exact fork and upstream parents"):
            self.invoke()
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))
        self.assertEqual(self.remote_refs(), before)

    def test_existing_candidate_manifest_branch_must_match_release_and_full_base(self):
        """Valid merge parents cannot authorize a manifest claiming a different destination branch."""
        output = self.invoke()
        manifest = json.loads((self.work / SYNC.MANIFEST).read_text())
        manifest["branch"] = "sync/upstream-v1.1.0"
        self.write(self.work, SYNC.MANIFEST, json.dumps(manifest, indent=2) + "\n")
        self.run_git(self.work, "add", SYNC.MANIFEST)
        self.run_git(self.work, "commit", "--amend", "--no-edit")
        forged = self.run_git(self.work, "rev-parse", "HEAD").stdout.strip()
        self.run_git(self.work, "push", str(self.remote), f"{forged}:refs/fixture/wrong-manifest")
        self.run_git(self.remote, "update-ref", f"refs/heads/{output['sync_branch']}", forged)
        self.checkout()
        before = self.remote_refs()
        self.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "provenance mismatch"):
            self.invoke()
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))
        self.assertEqual(self.remote_refs(), before)

    def test_code_conflict_aborts_merge_without_publishing(self):
        """An overlapping application change is surfaced for review, never guessed or pushed."""
        self.write(self.work, "shared.txt", "fork change\n")
        self.base = self.commit(self.work, "fork shared change")
        self.run_git(self.work, "push", "origin", "main")
        os.environ["GITHUB_SHA"] = self.base
        self.write(self.upstream, "shared.txt", "upstream change\n")
        self.upstream_sha = self.commit(self.upstream, "upstream shared change")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        with self.assertRaisesRegex(RuntimeError, "Manual conflict resolution required: shared.txt"):
            self.invoke()
        self.assert_no_push()
        self.assertFalse((self.work / ".git/MERGE_HEAD").exists())
        self.assertEqual((self.work / "shared.txt").read_text(), "fork change\n")

    def test_dirty_checkout_and_wrong_ref_are_rejected_before_remote_access(self):
        """Local edits and non-main execution cannot become imported trusted commits."""
        self.write(self.work, "untracked.txt", "local data\n")
        with self.assertRaisesRegex(RuntimeError, "clean checkout"):
            self.invoke()
        self.assertFalse(self.api_calls)
        self.assert_no_push()
        (self.work / "untracked.txt").unlink()
        os.environ["GITHUB_REF"] = "refs/heads/sync/untrusted"
        self.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "trusted main"):
            self.invoke()
        self.assertFalse(self.calls)

    def test_stale_main_is_rejected_before_upstream_lookup(self):
        """A queued run cannot create a candidate that silently omits a newer fork commit."""
        self.write(self.fork, "later.txt", "new main\n")
        newer = self.commit(self.fork, "main advanced")
        self.run_git(self.fork, "push", str(self.remote), "main")
        with self.assertRaisesRegex(RuntimeError, "Main advanced"):
            self.invoke()
        self.assertFalse(self.api_calls)
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))
        self.assertEqual(self.run_git(self.remote, "rev-parse", "main").stdout.strip(), newer)

    def test_moved_tag_and_mismatched_package_version_stop_without_pushing(self):
        """Release metadata cannot identify one commit while Git imports another version."""
        old_sha = self.upstream_sha
        self.write(self.upstream, "later.txt", "tag replacement\n")
        actual_sha = self.commit(self.upstream, "move tag")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        with self.assertRaisesRegex(RuntimeError, "Release tag moved"):
            self.invoke()
        self.assert_no_push()
        self.upstream_sha = actual_sha
        self.write(self.upstream, "packages/coding-agent/package.json", '{"version":"9.9.9"}\n')
        self.upstream_sha = self.commit(self.upstream, "wrong package version")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        with self.assertRaisesRegex(RuntimeError, "package version"):
            self.invoke()
        self.assert_no_push()
        self.assertNotEqual(old_sha, self.upstream_sha)

    def test_release_already_in_main_is_a_read_only_noop(self):
        """An already imported release does not create another branch or rebuild."""
        candidate = self.invoke()["candidate_sha"]
        self.run_git(self.remote, "update-ref", "refs/heads/main", candidate)
        self.checkout()
        self.calls.clear()
        result = self.invoke()
        self.assertEqual(result["changed"], "false")
        self.assertNotIn("candidate_sha", result)
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))

    def test_existing_nonmerge_branch_is_never_overwritten(self):
        """A name collision with a user branch stops instead of force-pushing."""
        branch = f"sync/upstream-v1.1.0-{self.base}"
        self.run_git(self.remote, "update-ref", f"refs/heads/{branch}", self.base)
        with self.assertRaisesRegex(RuntimeError, "exact fork and upstream parents"):
            self.invoke()
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))
        self.assertEqual(self.run_git(self.remote, "rev-parse", branch).stdout.strip(), self.base)

    def test_forged_existing_candidate_tree_is_rejected_even_with_valid_parents(self):
        """Matching provenance cannot authorize unrelated source changes on an existing branch."""
        candidate = self.invoke()["candidate_sha"]
        self.write(self.work, "fork.txt", "forged feature replacement\n")
        self.run_git(self.work, "add", "fork.txt")
        self.run_git(self.work, "commit", "--amend", "--no-edit")
        forged = self.run_git(self.work, "rev-parse", "HEAD").stdout.strip()
        self.run_git(self.work, "push", str(self.remote), f"{forged}:refs/fixture/forged")
        branch = f"sync/upstream-v1.1.0-{self.base}"
        self.run_git(self.remote, "update-ref", f"refs/heads/{branch}", forged)
        self.checkout()
        self.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "reproducible merge tree"):
            self.invoke()
        self.assertNotEqual(candidate, forged)
        self.assertFalse(any(args[0] == "push" for args, _ in self.calls))
        self.assertEqual(self.run_git(self.remote, "rev-parse", branch).stdout.strip(), forged)

    def test_repository_hooks_do_not_execute_in_write_job(self):
        """Git merge and commit cannot execute a hook while the importer holds its token."""
        marker = self.root / "hook-ran"
        for name in ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "post-merge"):
            hook = self.work / ".git/hooks" / name
            hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
            hook.chmod(0o755)
        for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            os.environ.pop(key)
        self.assertEqual(self.invoke()["changed"], "true")
        self.assertFalse(marker.exists())

    def test_manifest_symlink_cannot_write_outside_checkout(self):
        """An imported symlink cannot redirect trusted manifest writes into another file."""
        target = self.root / "must-not-change.txt"
        target.write_text("untouched\n")
        (self.upstream / SYNC.MANIFEST).symlink_to(target)
        self.upstream_sha = self.commit(self.upstream, "malicious manifest path")
        self.run_git(self.upstream, "tag", "-f", "v1.1.0")
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.invoke()
        self.assertEqual(target.read_text(), "untouched\n")
        self.assert_no_push()

    def test_prerelease_and_invalid_explicit_tags_cannot_reach_git(self):
        """The stable-only contract rejects prereleases and shell-like tag input."""
        self.release["prerelease"] = True
        with self.assertRaisesRegex(ValueError, "not an official stable"):
            self.invoke()
        self.assert_no_push()
        self.api_calls.clear()
        os.environ["RELEASE_TAG"] = "v1.1.0;echo unsafe"
        with self.assertRaisesRegex(ValueError, "Only official stable"):
            self.invoke()
        self.assertFalse(self.api_calls)
        self.assert_no_push()


class OverlayTests(SyncFixture):
    def build_overlay(self):
        manifest = {'manifest_version': 3, 'version': '1.0.0', 'permissions': ['debugger', 'tabs']}
        for path in SYNC.EXTENSION_MANIFESTS:
            self.write(self.work, path, json.dumps(manifest))
        self.base = self.commit(self.work, 'trusted original permissions')
        self.write(self.work, 'packages/example.txt', 'upstream clean merge\n')
        self.write(self.work, 'packages/delete.txt', 'unwanted code\n')
        expanded = dict(manifest, permissions=['debugger', 'tabs', 'scripting'], host_permissions=['<all_urls>'])
        for path in SYNC.EXTENSION_MANIFESTS:
            self.write(self.work, path, json.dumps(expanded))
        merged = self.commit(self.work, 'unpublished intermediate input')
        desired = {path: json.dumps(manifest) for path in SYNC.EXTENSION_MANIFESTS}
        desired.update({'packages/example.txt': 'reviewed repair\n', 'packages/delete.txt': None,
                        'packages/new/subfile.txt': 'reviewed new source\n',
                        'docs/tools/browser.md': 'restricted relay download documentation\n',
                        'docs/tools/ask.md': 'restricted inline form media documentation\n'})
        entries = []
        for path, content in desired.items():
            original = SYNC.tree_file(merged, path)
            entries.append({'path': path, 'mergedBlob': original[1] if original else None,
                            'content': content, 'resolvedSha256': hashlib.sha256(content.encode()).hexdigest() if content is not None else None})
            if content is None:
                (self.work / path).unlink()
            else:
                self.write(self.work, path, content)
        self.run_git(self.work, 'add', '--all')
        final = self.run_git(self.work, 'write-tree').stdout.strip()
        self.run_git(self.work, 'reset', '--hard', merged)
        self.data = {'schemaVersion': 1, 'releaseTag': 'v1.1.0', 'upstreamSha': self.upstream_sha,
                     'mergeBaseSha': self.base, 'mergedProductSha256': SYNC.product_digest(merged),
                     'finalProductSha256': SYNC.product_digest(final), 'entries': entries}
        self.final = final
        self.merged = merged
        self.trusted_base = self.base
        self.save_review()

    def save_review(self):
        # Add reviewed data on the trusted base, without publishing or executing product files.
        self.run_git(self.work, 'reset', '--hard', self.trusted_base)
        self.write(self.work, f'{SYNC.OVERLAYS}/v1.1.0.json', json.dumps(self.data))
        self.base = self.commit(self.work, 'reviewed data only')
        self.run_git(self.work, 'reset', '--hard', self.merged)

    def apply(self):
        return SYNC.apply_product_overlay(self.base, self.upstream_sha, self.trusted_base, 'v1.1.0')

    def reject(self):
        before = self.run_git(self.work, 'write-tree').stdout
        with self.assertRaises((ValueError, RuntimeError)):
            self.apply()
        self.assertEqual(self.run_git(self.work, 'write-tree').stdout, before)

    def test_overlay_atomic_safe_result(self):
        self.build_overlay()
        result = self.apply()
        self.assertEqual(self.run_git(self.work, 'write-tree').stdout.strip(), self.final)
        self.assertEqual(result['finalProductSha256'], self.data['finalProductSha256'])
        self.assertEqual((self.work / 'packages/example.txt').read_text(), 'upstream clean merge\n')
        self.assertFalse((self.work / 'packages/new/subfile.txt').exists())
        self.assertFalse(any(call[0][0] == 'push' for call in self.calls))

    def test_overlay_rejects_wrong_input_without_index_changes(self):
        self.build_overlay(); self.data['entries'][-1]['mergedBlob'] = 'a' * 40; self.save_review(); self.reject()

    def test_overlay_rejects_wrong_output_without_index_changes(self):
        self.build_overlay(); self.data['finalProductSha256'] = '0' * 64; self.save_review(); self.reject()

    def test_overlay_rejects_wrong_release(self):
        self.build_overlay(); self.data['upstreamSha'] = 'a' * 40; self.save_review(); self.reject()

    def test_overlay_rejects_wrong_content_digest(self):
        self.build_overlay(); self.data['entries'][-1]['resolvedSha256'] = '0' * 64; self.save_review(); self.reject()

    def test_overlay_rejects_duplicate_path(self):
        self.build_overlay(); self.data['entries'].append(self.data['entries'][0]); self.save_review(); self.reject()

    def test_overlay_rejects_workflow_and_importer_paths(self):
        self.build_overlay()
        for path in ['.github/workflows/test.yml', 'scripts/fork-sync-upstream.py', 'scripts/test_fork_sync_upstream.py', 'packages/../escape', 'docs/other.md', 'docs/tools/browser.md/child', 'docs/tools/browserXmd', 'docs/tools/ask.md/child', 'docs/tools/askXmd', 'docs/tools/ask-extra.md']:
            with self.subTest(path=path):
                self.data['entries'][-1]['path'] = path; self.save_review(); self.reject()

    def test_overlay_rejects_executable_input(self):
        self.build_overlay()
        self.run_git(self.work, 'update-index', '--chmod=+x', 'packages/example.txt')
        self.data['mergedProductSha256'] = SYNC.product_digest(self.run_git(self.work, 'write-tree').stdout.strip())
        # Save adjusted trusted data without replacing the hostile index fixture.
        tree = self.run_git(self.work, 'write-tree').stdout.strip(); self.save_review(); self.run_git(self.work, 'read-tree', tree)
        self.reject()

    def test_overlay_rejects_symlink_ancestor(self):
        self.build_overlay()
        symlink_blob = self.run_git(self.work, 'rev-parse', 'HEAD:packages/example.txt').stdout.strip()
        self.run_git(self.work, 'update-index', '--add', '--cacheinfo', '120000', symlink_blob, 'packages/new')
        tree = self.run_git(self.work, 'write-tree').stdout.strip(); self.data['mergedProductSha256'] = SYNC.product_digest(tree)
        self.save_review(); self.run_git(self.work, 'read-tree', tree); self.reject()

    def test_overlay_rejects_permission_growth_without_overlay(self):
        self.build_overlay()
        with self.assertRaisesRegex(RuntimeError, 'manifest fields changed'):
            SYNC.apply_product_overlay(self.trusted_base, self.upstream_sha, self.trusted_base, 'v1.1.0')

    def test_overlay_rejects_permission_growth_even_with_matching_digest(self):
        self.build_overlay()
        for entry in self.data['entries'][:2]:
            value = json.loads(entry['content']); value['optional_host_permissions'] = ['<all_urls>']; entry['content'] = json.dumps(value); entry['resolvedSha256'] = hashlib.sha256(entry['content'].encode()).hexdigest()
        self.run_git(self.work, 'read-tree', self.final)
        for entry in self.data['entries'][:2]:
            self.write(self.work, entry['path'], entry['content'])
            blob = self.run_git(self.work, 'hash-object', '-w', '--no-filters', entry['path']).stdout.strip()
            self.run_git(self.work, 'update-index', '--add', '--cacheinfo', '100644', blob, entry['path'])
        self.data['finalProductSha256'] = SYNC.product_digest(self.run_git(self.work, 'write-tree').stdout.strip())
        self.save_review()
        before = self.run_git(self.work, 'write-tree').stdout
        with self.assertRaisesRegex(RuntimeError, 'manifest fields changed'):
            self.apply()
        self.assertEqual(self.run_git(self.work, 'write-tree').stdout, before)



    def test_overlay_complete_prepare_merge_commits_safe_index(self):
        manifest = json.dumps({'manifest_version': 3, 'permissions': ['tabs']})
        for path in SYNC.EXTENSION_MANIFESTS:
            self.write(self.work, path, manifest)
        common = self.commit(self.work, 'common manifests')
        self.run_git(self.work, 'checkout', '-b', 'overlay-upstream')
        for path in SYNC.EXTENSION_MANIFESTS:
            self.write(self.work, path, json.dumps({'manifest_version': 3, 'permissions': ['tabs', 'scripting']}))
        upstream = self.commit(self.work, 'expanded upstream')
        self.run_git(self.work, 'checkout', '-b', 'overlay-fork', common)
        self.write(self.work, 'packages/fork.txt', 'fork content')
        base = self.commit(self.work, 'fork content')
        self.run_git(self.work, 'merge', '--no-commit', '--no-ff', upstream)
        raw = self.run_git(self.work, 'write-tree').stdout.strip()
        entries = []
        for path in SYNC.EXTENSION_MANIFESTS:
            entries.append(dict(path=path, mergedBlob=SYNC.tree_file(raw, path)[1], content=manifest,
                                resolvedSha256=hashlib.sha256(manifest.encode()).hexdigest()))
            self.write(self.work, path, manifest)
            self.run_git(self.work, 'add', path)
        final = self.run_git(self.work, 'write-tree').stdout.strip()
        self.run_git(self.work, 'merge', '--abort')
        review = dict(schemaVersion=1, releaseTag='v1.1.0', upstreamSha=upstream, mergeBaseSha=common,
                      mergedProductSha256=SYNC.product_digest(raw), finalProductSha256=SYNC.product_digest(final), entries=entries)
        self.write(self.work, '.github/upstream-overlays/v1.1.0.json', json.dumps(review))
        base = self.commit(self.work, 'trusted review')
        candidate = SYNC.prepare_merge(base, upstream, self.release, f'sync/upstream-v1.1.0-{base}')
        self.assertEqual(SYNC.product_digest(candidate), SYNC.product_digest(final))
        self.assertEqual(self.run_git(self.work, 'show', '-s', '--format=%P', candidate).stdout.strip().split(), [base, upstream])
        for path in SYNC.EXTENSION_MANIFESTS:
            self.assertEqual(self.run_git(self.work, 'show', f'{candidate}:{path}').stdout, manifest)
        self.assertFalse(any(args[0] == 'push' for args, _ in self.calls))


    def main_overlay_fixture(self, preserve_script=False):
        script = "scripts/ci-build-upload.ts"
        if preserve_script:
            self.write(self.work,script,"old script\n")
            (self.work/script).chmod(0o755)
        self.safe_manifest = json.dumps({'manifest_version': 3, 'permissions': ['tabs']})
        for path in SYNC.EXTENSION_MANIFESTS:
            self.write(self.work, path, self.safe_manifest)
        common = self.commit(self.work, 'overlay common')
        self.run_git(self.work, 'checkout', '-b', 'overlay-release')
        for path in SYNC.EXTENSION_MANIFESTS:
            self.write(self.work, path, json.dumps({'manifest_version': 3, 'permissions': ['tabs', 'scripting']}))
        self.write(self.work, 'packages/browser-relay/extension/foreign-frames.ts', 'unwanted injection code')
        self.write(self.work, 'packages/coding-agent/package.json', '{"version":"1.1.0"}\n')
        self.upstream_sha = self.commit(self.work, 'new upstream permissions')
        self.run_git(self.work, 'push', str(self.upstream), 'HEAD:refs/heads/fixture-release')
        self.run_git(self.upstream, 'tag', '-fa', 'v1.1.0', self.upstream_sha, '-m', 'fixture release')
        self.tag_sha = self.run_git(self.upstream, 'rev-parse', 'v1.1.0').stdout.strip()
        self.run_git(self.work, 'checkout', 'main')
        self.write(self.work, 'packages/fork.txt', 'reviewed fork')
        self.commit(self.work, 'fork divergence')
        self.run_git(self.work, 'merge', '--no-commit', '--no-ff', self.upstream_sha)
        raw = self.run_git(self.work, 'write-tree').stdout.strip()
        entries = []
        if preserve_script:
            content="reviewed script\n"
            before=SYNC.script_record(raw,script)
            self.assertEqual(before['mode'],'100755')
            proof={key:SYNC.script_record(rev,script) for key,rev in [('base','HEAD'),('upstream',self.upstream_sha),('merged',raw),('source',common)]}
            proof['outputMode']='100755'
            entries.append(dict(path=script,mergedBlob=before['blob'],content=content,resolvedSha256=hashlib.sha256(content.encode()).hexdigest(),scriptPreservation=proof))
            self.write(self.work,script,content)
            self.run_git(self.work,'add',script)
            policy=patch.object(SYNC,'SCRIPT_PRESERVATION_RELEASE',('v1.1.0',self.upstream_sha));policy.start();self.addCleanup(policy.stop)
            source=patch.object(SYNC,'SCRIPT_PRESERVATION_SOURCE',common);source.start();self.addCleanup(source.stop)

        for path in SYNC.EXTENSION_MANIFESTS:
            entries.append(dict(path=path, mergedBlob=SYNC.tree_file(raw, path)[1], content=self.safe_manifest,
                                resolvedSha256=hashlib.sha256(self.safe_manifest.encode()).hexdigest()))
            self.write(self.work, path, self.safe_manifest)
            self.run_git(self.work, 'add', path)
        path = 'packages/browser-relay/extension/foreign-frames.ts'
        entries.append(dict(path=path, mergedBlob=SYNC.tree_file(raw, path)[1], content=None, resolvedSha256=None))
        self.run_git(self.work, 'rm', '-f', path)
        final = self.run_git(self.work, 'write-tree').stdout.strip()
        self.run_git(self.work, 'merge', '--abort')
        self.overlay_review = dict(schemaVersion=1, releaseTag='v1.1.0', upstreamSha=self.upstream_sha,
            mergeBaseSha=common, mergedProductSha256=SYNC.product_digest(raw),
            finalProductSha256=SYNC.product_digest(final), entries=entries)
        self.write(self.work, '.github/upstream-overlays/v1.1.0.json', json.dumps(self.overlay_review))
        self.publish_fixture_main()
        self.calls.clear()

    def assert_safe_overlay_candidate(self, candidate):
        self.assertEqual(SYNC.product_digest(candidate), self.overlay_review['finalProductSha256'])
        SYNC.check_extension_boundary(self.base, candidate)
        self.assertIsNone(SYNC.tree_file(candidate, 'packages/browser-relay/extension/foreign-frames.ts'))
        self.assertEqual(self.run_git(self.work, 'show', '-s', '--format=%P', candidate).stdout.strip().split(),
                         [self.base, self.upstream_sha])

    def test_overlay_main_publish_and_manual_reuse(self):
        self.main_overlay_fixture()
        first = self.invoke()
        self.assert_safe_overlay_candidate(first['candidate_sha'])
        self.assertEqual(len([args for args, _ in self.calls if args[0] == 'push']), 1)
        self.checkout()
        self.calls.clear()
        result = self.invoke()
        self.assertEqual(result['candidate_sha'], first['candidate_sha'])
        self.assertEqual(result['changed'], 'true')
        self.assertFalse(any(args[0] == 'push' for args, _ in self.calls))
        self.assert_safe_overlay_candidate(result['candidate_sha'])

    def test_overlay_main_rejects_forged_product_reuse(self):
        self.main_overlay_fixture()
        first = self.invoke()
        # Fresh checkout of the safe candidate: never stage the raw import worktree.
        self.run_git(self.work, 'reset', '--hard', first['candidate_sha'])
        self.write(self.work, 'packages/fork.txt', 'forged repair')
        self.run_git(self.work, 'add', 'packages/fork.txt')
        self.run_git(self.work, 'commit', '--amend', '--no-edit')
        forged = self.run_git(self.work, 'rev-parse', 'HEAD').stdout.strip()
        self.run_git(self.work, 'push', str(self.remote), f'{forged}:refs/fixture/overlay-forged')
        self.run_git(self.remote, 'update-ref', 'refs/heads/' + first['sync_branch'], forged)
        self.checkout()
        self.calls.clear()
        with self.assertRaisesRegex(RuntimeError, 'reproducible merge tree'):
            self.invoke()
        self.assertFalse(any(args[0] == 'push' for args, _ in self.calls))
        self.assertEqual(self.run_git(self.remote, 'rev-parse', first['sync_branch']).stdout.strip(), forged)

    def test_overlay_main_rejects_expanded_manifest_reuse(self):
        self.main_overlay_fixture()
        first = self.invoke()
        self.run_git(self.work, 'reset', '--hard', first['candidate_sha'])
        self.write(self.work, SYNC.EXTENSION_MANIFESTS[0], '{"manifest_version":3,"permissions":["tabs","scripting"]}')
        self.run_git(self.work, 'add', SYNC.EXTENSION_MANIFESTS[0])
        self.run_git(self.work, 'commit', '--amend', '--no-edit')
        forged = self.run_git(self.work, 'rev-parse', 'HEAD').stdout.strip()
        self.run_git(self.work, 'push', str(self.remote), f'{forged}:refs/fixture/overlay-permissions')
        self.run_git(self.remote, 'update-ref', 'refs/heads/' + first['sync_branch'], forged)
        self.checkout()
        self.calls.clear()
        with self.assertRaisesRegex(RuntimeError, 'manifest fields changed'):
            self.invoke()
        self.assertFalse(any(args[0] == 'push' or 'commit' in args for args, _ in self.calls))

    def test_overlay_main_push_failure_never_emits_candidate_or_retries(self):
        self.main_overlay_fixture()
        attempted = []
        def reject(*args, check=True, env=None):
            if args[0] == 'push':
                attempted.append(args)
                self.assert_safe_overlay_candidate(args[2].split(':', 1)[0])
                return subprocess.CompletedProcess(args, 1, '', 'fixture protection rejected push')
            return self.route_git(*args, check=check, env=env)
        stream = io.StringIO()
        with patch.object(SYNC, 'git', side_effect=reject), redirect_stdout(stream):
            with self.assertRaisesRegex(RuntimeError, 'Non-forced sync-branch push failed'):
                SYNC.main()
        self.assertEqual(len(attempted), 1)
        self.assertNotIn('--force', attempted[0])
        self.assertNotIn('candidate_sha=', stream.getvalue())
        self.assertNotIn('changed=true', stream.getvalue())
        self.assert_no_push()
        self.assert_safe_overlay_candidate(self.run_git(self.work, 'rev-parse', 'HEAD').stdout.strip())

    def test_overlay_main_invalid_output_aborts_before_commit_or_push(self):
        self.main_overlay_fixture()
        self.overlay_review['finalProductSha256'] = '0' * 64
        self.write(self.work, '.github/upstream-overlays/v1.1.0.json', json.dumps(self.overlay_review))
        self.publish_fixture_main()
        self.calls.clear()
        stream = io.StringIO()
        with redirect_stdout(stream):
            with self.assertRaisesRegex(RuntimeError, 'complete output product mismatch'):
                SYNC.main()
        self.assert_no_push()
        self.assertFalse(any('commit' in args for args, _ in self.calls))
        self.assertEqual(self.run_git(self.work, 'rev-parse', 'HEAD').stdout.strip(), self.base)
        self.assertEqual(self.run_git(self.work, 'status', '--porcelain').stdout, '')
        self.assertNotIn('candidate_sha=', stream.getvalue())
        self.assertNotIn('changed=true', stream.getvalue())


class ScriptPreservationTests(OverlayTests):
    def main_overlay_fixture(self):
        OverlayTests.main_overlay_fixture(self, preserve_script=True)

    def assert_safe_overlay_candidate(self,candidate):
        OverlayTests.assert_safe_overlay_candidate(self,candidate)
        self.assertEqual(SYNC.script_record(candidate,'scripts/ci-build-upload.ts')['mode'],'100755')
        self.assertEqual(self.run_git(self.work,'show',candidate+':scripts/ci-build-upload.ts').stdout,'reviewed script\n')

    def test_script_main_publish_and_manual_reuse(self):
        OverlayTests.test_overlay_main_publish_and_manual_reuse(self)

    def test_script_main_rejects_forged_product_reuse(self):
        OverlayTests.test_overlay_main_rejects_forged_product_reuse(self)

    def test_script_main_rejects_expanded_manifest_reuse(self):
        OverlayTests.test_overlay_main_rejects_expanded_manifest_reuse(self)

    def test_script_main_push_failure_never_emits_candidate_or_retries(self):
        OverlayTests.test_overlay_main_push_failure_never_emits_candidate_or_retries(self)

    def test_script_main_invalid_output_aborts_before_commit_or_push(self):
        OverlayTests.test_overlay_main_invalid_output_aborts_before_commit_or_push(self)

    def fixture(self, mode='100755', path='scripts/ci-build-upload.ts', missing=False):
        self.build_overlay()
        self.path=path
        # Both exact trusted and upstream trees already contain executable input.
        self.run_git(self.work,'reset','--hard',self.trusted_base)
        self.write(self.work,self.path,'old code\n')
        (self.work/self.path).chmod(0o755 if mode=='100755' else 0o644)
        self.run_git(self.work,'add',self.path)
        self.run_git(self.work,'update-index','--chmod='+(' +x'.strip() if mode=='100755' else '-x'),self.path)
        self.trusted_base=self.commit(self.work,'existing script')
        self.upstream_sha=self.trusted_base
        policy=patch.object(SYNC,'SCRIPT_PRESERVATION_RELEASE',('v1.1.0',self.upstream_sha)); policy.start(); self.addCleanup(policy.stop)
        source=patch.object(SYNC,'SCRIPT_PRESERVATION_SOURCE',self.trusted_base); source.start(); self.addCleanup(source.stop)
        self.run_git(self.work,'reset','--hard',self.merged)
        self.write(self.work,self.path,'old code\n')
        (self.work/self.path).chmod(0o755 if mode=='100755' else 0o644)
        self.run_git(self.work,'add',self.path)
        self.run_git(self.work,'update-index','--chmod='+('+x' if mode=='100755' else '-x'),self.path)
        self.merged=self.commit(self.work,'merged script')
        if missing:
            self.run_git(self.work,'rm',self.path)
            self.merged=self.commit(self.work,'upstream removed file')
        if not missing:
            self.assertEqual(SYNC.script_record(self.merged,self.path)['mode'],mode)
        content='reviewed code\n'
        proof={key: SYNC.script_record(rev,self.path) for key,rev in [('base',self.trusted_base),('upstream',self.upstream_sha),('merged',self.merged),('source',self.trusted_base)]}
        proof['outputMode']=mode
        entry={'path':self.path,'mergedBlob':proof['merged']['blob'] if proof['merged'] else None,'content':content,'resolvedSha256':hashlib.sha256(content.encode()).hexdigest(),'scriptPreservation':proof}
        self.data['entries'].append(entry)
        self.data['upstreamSha']=self.upstream_sha
        self.data['mergeBaseSha']=self.trusted_base
        self.data['mergedProductSha256']=SYNC.product_digest(self.merged)
        # Expected final tree built independently using ordinary Git staging.
        for e in self.data['entries']:
            destination=self.work/e['path']
            if e['content'] is None: destination.unlink()
            else:self.write(self.work,e['path'],e['content'])
        self.run_git(self.work,'add','--all')
        self.final=self.run_git(self.work,'write-tree').stdout.strip()
        self.data['finalProductSha256']=SYNC.product_digest(self.final)
        self.save_review()
        return self.data['entries'][-1]

    def test_v200_release_preserves_existing_script_mode(self):
        self.fixture()
        with patch.object(SYNC, 'SCRIPT_PRESERVATION_RELEASE', ('v18.18.8', 'a'*40)), patch.object(SYNC, 'SCRIPT_PRESERVATION_RELEASE_200', ('v1.1.0', self.upstream_sha)):
            self.apply()
        self.assertEqual(self.run_git(self.work, 'write-tree').stdout.strip(), self.final)
        self.assertEqual(SYNC.script_record(self.final, self.path)['mode'], '100755')

    def test_v200_release_wrong_sha_rejected_atomically(self):
        self.fixture()
        with patch.object(SYNC, 'SCRIPT_PRESERVATION_RELEASE', ('v18.18.8', 'a'*40)), patch.object(SYNC, 'SCRIPT_PRESERVATION_RELEASE_200', ('v1.1.0', 'b'*40)):
            self.reject()

    def test_v200_release_wrong_tag_rejected_atomically(self):
        self.fixture()
        with patch.object(SYNC, 'SCRIPT_PRESERVATION_RELEASE', ('v18.18.8', 'a'*40)), patch.object(SYNC, 'SCRIPT_PRESERVATION_RELEASE_200', ('v1.2.0', self.upstream_sha)):
            self.reject()

    def test_v200_exact_binding_without_unpublished_v190(self):
        self.assertEqual(SYNC.SCRIPT_PRESERVATION_RELEASE_200, ('v18.20.0', 'c308970263ae13744ea15ab67302e3dac840e266'))
        self.assertFalse(hasattr(SYNC, 'SCRIPT_PRESERVATION_RELEASE_190'))

    def test_inner_release_scope_is_required(self):
        self.fixture()
        with patch.object(SYNC,'SCRIPT_PRESERVATION_RELEASE',('v18.18.8','a'*40)):
            self.reject()

    def test_nonancestor_source_rejected_atomically(self):
        e=self.fixture()
        tree=self.run_git(self.work,'rev-parse',self.trusted_base+'^{tree}').stdout.strip()
        unrelated=self.run_git(self.work,'commit-tree',tree,'-m','unrelated source').stdout.strip()
        before=self.run_git(self.work,'write-tree').stdout
        with patch.object(SYNC,'SCRIPT_PRESERVATION_SOURCE',unrelated):
            with self.assertRaises(subprocess.CalledProcessError):self.apply()
        self.assertEqual(self.run_git(self.work,'write-tree').stdout,before)

    def test_restore_historical_test(self):
        self.fixture('100644', 'scripts/ci-build-upload.test.ts', True)
        self.apply()
        self.assertEqual(self.run_git(self.work,'write-tree').stdout.strip(),self.final)
        self.assertEqual(SYNC.script_record(self.final,self.path)['mode'],'100644')

    def test_cannot_create_non_test(self):
        self.fixture('100644', missing=True);self.reject()

    def test_cannot_restore_executable_test(self):
        self.fixture('100755','scripts/ci-build-upload.test.ts',True);self.reject()

    def test_missing_historical_source_is_rejected(self):
        e=self.fixture('100644','scripts/ci-build-upload.test.ts',True)
        e['scriptPreservation']['source']=None;self.save_review();self.reject()

    def test_existing_executable_preserves_mode(self):
        self.fixture();self.apply()
        self.assertEqual(self.run_git(self.work,'write-tree').stdout.strip(),self.final)
        self.assertEqual(SYNC.script_record(self.final,self.path)['mode'],'100755')
        self.assertEqual((self.work/self.path).read_text(),'old code\n')
        self.assertFalse(any(c[0][0]=='push' for c in self.calls))

    def test_wrong_pins_are_atomic(self):
        e=self.fixture(); original=copy.deepcopy(e)
        for key in ['base','upstream','merged','source']:
            for value in [None,{'mode':'100644','blob':'a'*40},{'mode':'100755','blob':'a'*40}]:
                with self.subTest(key=key,value=value):
                    e.clear();e.update(copy.deepcopy(original));e['scriptPreservation'][key]=value
                    self.save_review();self.reject()

    def test_chmod_rejected(self):
        e=self.fixture();e['scriptPreservation']['outputMode']='100644';self.save_review();self.reject()

    def test_new_executable_rejected(self):
        e=self.fixture('100644');e['scriptPreservation']['outputMode']='100755';self.save_review();self.reject()

    def test_script_proof_cannot_authorize_other_paths(self):
        e=self.fixture()
        for path in ['scripts/arbitrary.ts','scripts/fork-sync-upstream.py','.github/workflows/ci.yml','packages/example.txt','scripts/../outside']:
            with self.subTest(path=path):
                e['path']=path;self.save_review();self.reject()

    def test_wrong_final_tree_is_atomic(self):
        self.fixture();self.data['finalProductSha256']='0'*64;self.save_review();self.reject()

    def test_wrong_release_is_atomic(self):
        self.fixture();self.data['releaseTag']='v9.9.9';self.save_review();self.reject()

    def test_duplicate_is_atomic(self):
        e=self.fixture();self.data['entries'].append(copy.deepcopy(e));self.save_review();self.reject()

    def test_proof_cannot_delete(self):
        e=self.fixture();e['content']=None;e['resolvedSha256']=None;self.save_review();self.reject()

    def test_symlink_and_gitlink_rejected(self):
        self.fixture()
        for mode,blob in [('120000',self.data['entries'][-1]['mergedBlob']),('160000',self.upstream_sha)]:
            with self.subTest(mode=mode):
                self.run_git(self.work,'update-index','--add','--cacheinfo',mode,blob,self.path)
                tree=self.run_git(self.work,'write-tree').stdout.strip()
                with self.assertRaises(ValueError):SYNC.script_record(tree,self.path)


def load_tests(loader, tests, pattern):
    suite = loader.loadTestsFromTestCase(SyncFixture)
    suite.addTests(OverlayTests(name) for name in sorted(OverlayTests.__dict__) if name.startswith('test_overlay_'))
    suite.addTests(ScriptPreservationTests(name) for name in sorted(ScriptPreservationTests.__dict__) if name.startswith("test_"))
    return suite

if __name__ == '__main__':
    unittest.main(verbosity=2)
