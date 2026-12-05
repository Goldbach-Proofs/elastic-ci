"""Unit tests for formal/deploy/jenkins/control_plane_merge_train.py."""

import hashlib
import unittest
from unittest.mock import Mock

import control_plane_merge_train as train


class FakeClient:
    def __init__(self, pending):
        self.pending = pending
        self.acked = []

    def call(self, method, path, *, params=None, body=None, extra_headers=None):
        if method == "GET" and path == "/api/v1/worker/archive/pending":
            return {"proofs": list(self.pending)}
        if method == "POST" and path == "/api/v1/worker/archive/ack":
            self.acked.append(body["archived"])
            return {"archived": len(body["archived"])}
        raise AssertionError(f"Unexpected call {method} {path}")


class FakeRepo:
    url = "https://github.com/CGandGameEngineLearner/goldbach-proofs.git"

    def __init__(self, start_sha, entries=None):
        self.start_sha = start_sha
        self._entries = dict(entries or {})
        self.appended = []
        self.pushed_branches = []
        self.direct_pushes = []
        self._seq = 0

    def fetch(self):
        return self.start_sha

    def entries(self, _rev, paths):
        return {k: v for k, v in self._entries.items() if k in paths}

    def append(self, parent, sources, message, author, email):
        self._seq += 1
        new_sha = f"{self._seq:040x}"
        self.appended.append((parent, sources, message, author, email, new_sha))
        return new_sha

    def push(self, rev):
        self.direct_pushes.append(rev)

    def git(self, *args, **_kwargs):
        if args and args[0] == "push":
            self.pushed_branches.append(args[-1])
            return Mock(returncode=0, stdout=b"", stderr=b"")
        raise AssertionError(f"Unexpected git {args}")


class FakeGitHubApp:
    def __init__(self, existing_commits=None):
        self.calls = []
        self.existing_commits = existing_commits or {}

    def request(self, method, path, data=None):
        self.calls.append((method, path, data))
        if method == "POST" and path.endswith("/pulls"):
            return {"number": 9001, "html_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/9001"}
        if method == "PUT" and path.endswith("/pulls/9001/merge"):
            return {"sha": "f" * 40, "merged": True}
        if method == "DELETE" and "/git/refs/heads/train/cp-" in path:
            return {}
        if method == "GET" and "/commits?" in path:
            for key, sha in self.existing_commits.items():
                if key in path:
                    return [{"sha": sha}]
            return []
        raise AssertionError(f"Unexpected GitHub API call {method} {path}")


def _make_item(mod, file_path, src, task_id="L-goldbach-demo", author="alice"):
    sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
    return {
        "module": mod,
        "task_id": task_id,
        "submission_id": "sub_123",
        "kind": "prove",
        "entry_file": file_path,
        "entry_sha256": sha,
        "files": {file_path: src},
        "files_sha256": {file_path: sha},
        "author_handle": author,
        "model": "gpt-test",
        "harness": "gb",
        "manifest": {"source_judge": {"engine": "leck"}},
    }


class ControlPlaneMergeTrainTests(unittest.TestCase):
    def test_pr_mode_creates_and_automerge_batch_pr_deletes_branch_and_acks(self):
        src1 = "theorem Conjectures.Goldbach.A : True := trivial\n"
        src2 = "theorem Conjectures.Goldbach.B : True := trivial\n"
        items = [
            _make_item("Conjectures.Goldbach.A", "lean/Conjectures/Goldbach/A.lean", src1, "L-goldbach-a", "alice"),
            _make_item("Conjectures.Goldbach.B", "lean/Conjectures/Goldbach/B.lean", src2, "L-goldbach-b", "bob"),
        ]
        client = FakeClient(items)
        repo = FakeRepo("1" * 40)
        app = FakeGitHubApp()
        refreshed = []

        summary = train.run_merge_train(
            client=client,
            app=app,
            repo=repo,
            mode="pr",
            can_use_pr=True,
            on_merged=refreshed.append,
        )

        self.assertEqual(summary["status"], "merged")
        self.assertEqual(summary["archived"], 2)
        self.assertEqual(summary["merged_sha"], "f" * 40)
        self.assertIn("/pull/9001", summary["pr_url"])
        self.assertEqual(len(repo.appended), 2)
        self.assertEqual(len(repo.pushed_branches), 1)
        self.assertEqual(refreshed, ["f" * 40])
        self.assertEqual(len(client.acked), 1)
        self.assertEqual(
            [a["module"] for a in client.acked[0]],
            ["Conjectures.Goldbach.A", "Conjectures.Goldbach.B"],
        )
        # Verify branch deletion happened after merge
        self.assertTrue(any(m == "DELETE" and "/git/refs/heads/train/cp-" in p for m, p, _ in app.calls))

    def test_reconciles_already_archived_proof_and_skips_conflicting_or_tampered_items(self):
        same_src = "theorem Conjectures.Goldbach.Same : True := trivial\n"
        conflict_src = "theorem Conjectures.Goldbach.Conflict : True := trivial\n"
        tampered = _make_item("Conjectures.Goldbach.Bad", "lean/Conjectures/Goldbach/Bad.lean", "theorem x : True := trivial\n")
        tampered["entry_sha256"] = "0" * 64

        items = [
            _make_item("Conjectures.Goldbach.Same", "lean/Conjectures/Goldbach/Same.lean", same_src),
            _make_item("Conjectures.Goldbach.Conflict", "lean/Conjectures/Goldbach/Conflict.lean", conflict_src),
            tampered,
        ]
        entries = {
            "lean/Conjectures/Goldbach/Same.lean": {
                "type": "blob",
                "mode": "100644",
                "sha": train.git_blob_sha(same_src.encode("utf-8")),
            },
            "lean/Conjectures/Goldbach/Conflict.lean": {
                "type": "blob",
                "mode": "100644",
                "sha": train.git_blob_sha(b"-- different content on main\n"),
            },
        }
        client = FakeClient(items)
        repo = FakeRepo("2" * 40, entries=entries)
        app = FakeGitHubApp(existing_commits={"Same.lean": "e" * 40})

        summary = train.run_merge_train(client=client, app=app, repo=repo, mode="pr", can_use_pr=True)
        self.assertEqual(summary["status"], "reconciled")
        self.assertEqual(summary["archived"], 1)
        self.assertEqual(len(repo.appended), 0)
        self.assertEqual(client.acked[0], [{"module": "Conjectures.Goldbach.Same", "commit_sha": "e" * 40, "pr_url": ""}])

    def test_dry_run_makes_no_mutations(self):
        src = "theorem Conjectures.Goldbach.Dry : True := trivial\n"
        client = FakeClient([_make_item("Conjectures.Goldbach.Dry", "lean/Conjectures/Goldbach/Dry.lean", src)])
        repo = FakeRepo("3" * 40)
        app = FakeGitHubApp()

        summary = train.run_merge_train(client=client, app=app, repo=repo, dry_run=True)
        self.assertEqual(summary["status"], "dry_run")
        self.assertEqual(summary["would_archive"], 1)
        self.assertEqual(repo.appended, [])
        self.assertEqual(client.acked, [])


if __name__ == "__main__":
    unittest.main()
