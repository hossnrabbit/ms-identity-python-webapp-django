"""Offline tests for the GitHub-only Django helper update policy."""

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import agents, audit_delta, maintenance as m


OLD, NEW, BASE = "1" * 40, "2" * 40, "3" * 40
REPO = "example/sample"
ORIGINAL = m.PREFIX + "refs/heads/0.9.zip\nrequests>=2,<3\n"


class Feed:
    def __init__(self):
        self.docs = 'pip install "' + m.PREFIX + 'refs/heads/0.10.zip"\n'
        self.runtime = ">=3.8"
        self.version = "0.10.0"
        self.history = "Identity 0.10.0"
        self.origin = "ms-identity-python"
        self.compare = "ahead"
        self.files = []
        self.count = None
        self.sample_base = BASE
        self.lines = [("0.9", OLD), ("0.10", NEW)]
        self.versions = {OLD: "0.9.2"}

    def __call__(self, path, pages=False):
        if path.endswith("/pulls?state=open&per_page=100"):
            assert pages
            return [{"number": 17, "head": {"sha": BASE}}]
        if path.endswith("/pulls/17"):
            return {"changed_files": self.count if self.count is not None else len(self.files),
                    "head": {"sha": BASE}}
        if path.endswith("/pulls/17/files?per_page=100"):
            assert pages
            return self.files
        if path in ("repos/" + REPO, "repos/" + m.SOURCE):
            return {"default_branch": "main"}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": self.sample_base if path.startswith("repos/" + REPO) else BASE}}
        if path.endswith("/branches?per_page=100"):
            assert pages
            return [{"name": n, "commit": {"sha": s}} for n, s in
                    [("main", BASE), ("0.10-dev", BASE)] + self.lines]
        if "/compare/" in path:
            return {"status": self.compare, "merge_base_commit": {"sha": OLD}}
        if "/contents/" in path:
            file, sha = path.split("/contents/")[1].split("?ref=")
            content = {
                "README.md": self.docs,
                "setup.cfg": ("[metadata]\nname = {}\nversion = attr: identity.__version__\n"
                              "[options]\npython_requires = {}\n[options.extras_require]\n"
                              "django =\n    django>=3.2,<6\n").format(
                                  self.origin, self.runtime if sha == NEW else ">=3.8"),
                "identity/__init__.py": "from .version import __version__",
                "identity/version.py": "__version__ = {!r}".format(
                    self.version if sha == NEW else self.versions.get(sha)),
            }[file]
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(content.encode()).decode()}
        if "/commits?sha=" in path:
            sha = path.split("sha=")[1].split("&")[0]
            msg = self.history if sha == NEW else "Identity " + self.versions[sha]
            return [{"sha": OLD, "commit": {"message": msg}}]
        raise AssertionError(path)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.feed = Feed()
        mock = patch.object(m, "api", side_effect=self.feed)
        self.api = mock.start()
        self.addCleanup(mock.stop)

    def plan(self, text=ORIGINAL):
        with patch.object(m, "base_text", return_value=text):
            return m.plan_update(REPO, BASE)

    def test_discovers_immutable_update_from_branch_or_prior_sha(self):
        for ref in ("refs/heads/0.9", OLD):
            with self.subTest(ref=ref):
                manifest = ORIGINAL.replace("refs/heads/0.9", ref)
                plan = self.plan(manifest)
                self.assertEqual("update", plan["status"], plan)
                self.assertEqual("0.9.2", plan["current"]["version"])
                self.assertEqual("0.10.0", plan["target"]["version"])
                self.assertEqual(manifest.replace(ref, NEW), m.candidate(plan, manifest))

    def test_current_version_skips_without_rewriting(self):
        for ref in ("refs/heads/0.10", NEW):
            self.assertEqual("skip", self.plan(ORIGINAL.replace("refs/heads/0.9", ref))["status"])

    def test_default_branch_and_unknown_origin_rejected(self):
        for manifest in (ORIGINAL.replace("0.9.zip", "main.zip"),
                         ORIGINAL.replace(m.SOURCE.lower(), "someone/identity"),
                         ORIGINAL + "ms-identity-python[django]==1.0\n"):
            self.assertEqual("blocked", self.plan(manifest)["status"])

    def test_latest_must_be_documented_versioned_channel(self):
        for ref in ("main", "0.9", "0.11"):
            self.feed.docs = self.feed.docs.split("refs/heads/")[0] + 'refs/heads/' + ref + '.zip"'
            self.assertEqual("blocked", self.plan()["status"])

    def test_unavailable_or_inconsistent_release_evidence_blocks(self):
        for field, value in (("compare", "diverged"), ("history", "Unreleased snapshot"),
                             ("version", "0.10.0rc1"), ("version", "0.9.3"),
                             ("origin", "identity"), ("runtime", ">=3.9"), ("runtime", ">=3.8,<3.12")):
            with self.subTest(field=field):
                prior = getattr(self.feed, field)
                setattr(self.feed, field, value)
                self.assertEqual("blocked", self.plan()["status"])
                setattr(self.feed, field, prior)
        self.api.side_effect = m.Blocked("gh read failed")
        self.assertEqual("blocked", self.plan()["status"])

    def test_overlap_by_files_including_renames(self):
        self.feed.files = [{"filename": "README.md"}]
        self.assertEqual("update", self.plan()["status"])
        for change in ({"filename": m.MANIFEST},
                       {"filename": "renamed.txt", "previous_filename": m.MANIFEST}):
            self.feed.files = [change]
            plan = self.plan()
            self.assertEqual("skip", plan["status"])
            self.assertIn("#17", plan["reason"])
        self.feed.count = 3001
        self.assertEqual("blocked", self.plan()["status"])

    def test_rejected_latest_falls_back_once_without_downgrading(self):
        middle = "4" * 40
        self.feed.docs = self.feed.docs.replace("0.10", "0.11")
        self.feed.version, self.feed.history = "0.11.0", "Identity 0.11.0"
        self.feed.versions[middle] = "0.10.1"
        self.feed.lines = [("0.9", OLD), ("0.10", middle), ("0.11", NEW)]
        audits = iter([[{"package": "msal", "advisory": "X"}], []])
        with patch.object(m, "base_text", return_value=ORIGINAL), \
                patch.object(audit_delta, "delta", side_effect=lambda *a: {"new": next(audits)}):
            plan = audit_delta.select(REPO, BASE)
        self.assertEqual(("update", "0.10.1", "0.11.0"),
                         (plan["status"], plan["target"]["version"], plan["rejected"]))
        self.feed.lines.pop(1)
        with patch.object(m, "base_text", return_value=ORIGINAL), \
                patch.object(audit_delta, "delta", return_value={"new": ["advisory"]}):
            self.assertEqual("blocked", audit_delta.select(REPO, BASE)["status"])

    def test_exact_bounded_git_diff(self):
        plan = self.plan()
        cwd = Path.cwd()
        with tempfile.TemporaryDirectory(dir=cwd) as directory:
            os.chdir(directory)
            try:
                subprocess.run(["git", "init", "-q"], check=True)
                path = Path(m.MANIFEST)
                path.write_bytes(ORIGINAL.encode())
                subprocess.run(["git", "add", m.MANIFEST], check=True, capture_output=True)
                commit = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                          "-c", "commit.gpgsign=false", "commit", "-qm"]
                subprocess.run(commit + ["base"], check=True)
                plan["base"] = self.feed.sample_base = m.command("git", "rev-parse", "HEAD").decode().strip()
                m.edit(plan, apply=True)
                m.edit(plan)
                extra = Path("unexpected")
                extra.write_text("extra change")
                with self.assertRaises(m.Blocked):
                    m.edit(plan)
                extra.unlink()
                with path.open("ab") as stream:
                    stream.write(b"unexpected==1\n")
                with self.assertRaises(m.Blocked):
                    m.edit(plan)
                path.write_bytes(m.candidate(plan, ORIGINAL).encode())
                subprocess.run(["git", "add", m.MANIFEST], check=True, capture_output=True)
                subprocess.run(commit + ["candidate"], check=True)
                self.assertTrue(m.recheck(plan))
                self.feed.files = [{"filename": m.MANIFEST}]
                self.assertFalse(m.recheck(plan))
                self.feed.files = []
                with self.assertRaises(m.Blocked):
                    m.recheck(plan, {"base": plan["base"], "changes": [], "edits": [{}]})
                self.feed.sample_base = NEW
                with self.assertRaises(m.Blocked):
                    m.recheck(plan)
            finally:
                os.chdir(cwd)

    def test_rejects_tampered_plan(self):
        for key, value in (("commit", "main"), ("release", "https://example.com"),
                           ("version", "0.8.0"), ("requires_python", ">=3.10")):
            plan = self.plan()
            plan["target"][key] = value
            with self.assertRaises(m.Blocked):
                m.candidate(plan, ORIGINAL)

    def test_source_edits_are_replayed_exactly(self):
        plan, cwd = self.plan(), Path.cwd()
        with tempfile.TemporaryDirectory(dir=cwd) as directory:
            os.chdir(directory)
            try:
                subprocess.run(["git", "init", "-q"], check=True)
                Path("mysite").mkdir()
                Path(m.MANIFEST).write_bytes(ORIGINAL.encode())
                Path("mysite/views.py").write_bytes(b"import old\n")
                Path("keep.py").write_bytes(b"import old\n")
                git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                       "-c", "commit.gpgsign=false"]
                subprocess.run(git + ["add", "."], check=True, capture_output=True)
                subprocess.run(git + ["commit", "-qm", "base"], check=True)
                base = m.command("git", "rev-parse", "HEAD").decode().strip()
                plan["base"] = self.feed.sample_base = base
                self.assertEqual(["mysite/views.py"], list(m.production_sources(base)))
                edits = {"base": base, "changes": [{"path": "mysite/views.py", "reason": "renamed"}],
                         "edits": [{"path": "mysite/views.py", "before": "old", "after": "new"}]}
                m.edit(plan, apply=True, edits=edits)
                m.edit(plan, edits=edits)
                with self.assertRaises(m.Blocked):
                    m.edit(plan)
                subprocess.run(git + ["commit", "-qam", "candidate"], check=True, capture_output=True)
                self.assertTrue(m.recheck(plan, edits))
                with self.assertRaises(m.Blocked):
                    m.recheck(plan)
                self.feed.files = [{"filename": "mysite/views.py"}]
                self.assertFalse(m.recheck(plan, edits))
            finally:
                os.chdir(cwd)

    def test_unsafe_source_edits_rejected(self):
        sources = {"mysite/views.py": "a = 1\nb = 1\n"}

        def project(path="mysite/views.py", before="a = 1", after="a = 2", base=BASE):
            return m.project_edits({"base": base, "changes": [{"path": path, "reason": "API"}],
                                    "edits": [{"path": path, "before": before, "after": after}]},
                                   BASE, sources)
        self.assertEqual({"mysite/views.py": "a = 2\nb = 1\n"}, project())
        for bad in ({"path": "tests/test_views.py"}, {"path": "mysite/../ci/test-offline.sh"},
                    {"before": "= 1"}, {"before": "missing"}, {"after": "a = ("}, {"base": NEW}):
            with self.subTest(bad=bad), self.assertRaises(m.Blocked):
                project(**bad)


class AuditTests(unittest.TestCase):
    @staticmethod
    def report(*rows):
        return json.dumps({"dependencies": [
            {"name": n, "version": "1", "vulns": [{"id": i, "aliases": a} for i, a in v]}
            for n, v in rows] + [{"name": "ms-identity-python", "skip_reason": "not on PyPI"}]})

    def test_only_new_advisories_regress(self):
        installed = {"django": "1", "ms-identity-python": "1"}
        base = audit_delta.findings(self.report(("Django", [("PYSEC-1", ["CVE-1"])])), 1, installed)
        same = audit_delta.findings(self.report(("Django", [("GHSA-1", ["CVE-1"])])), 1, installed)
        worse = audit_delta.findings(
            self.report(("Django", [("PYSEC-1", ["CVE-1"]), ("PYSEC-2", [])])), 1, installed)
        self.assertEqual([], audit_delta.compare(base, same))
        self.assertEqual([{"package": "django", "advisory": "PYSEC-2"}],
                         audit_delta.compare(base, worse))

    def test_missing_evidence_blocks(self):
        installed = {"django": "1", "ms-identity-python": "1"}
        clean = self.report(("django", []))
        self.assertEqual({}, audit_delta.findings(clean, 0, installed))
        skipped = json.dumps({"dependencies": [{"name": "django", "skip_reason": "error"},
                                               {"name": "ms-identity-python", "skip_reason": "x"}]})
        for raw, code, expected in (("", 1, installed), (clean, 1, installed), (skipped, 0, installed),
                                    (clean, 0, dict(installed, msal="1")), ("{}", 0, installed)):
            with self.subTest(raw=raw, code=code), self.assertRaises(m.Blocked):
                audit_delta.findings(raw, code, expected)


class AgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "evidence/sdk").mkdir(parents=True)
        (self.root / "evidence/sdk.diff").write_text("diff")
        for target, value in (("production_sources", {"mysite/views.py": "import old\n"}),
                              ("base_text", "test")):
            mock = patch.object(m, target, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.plan = {"base": BASE, "current": {}, "target": {}}

    def repair(self, passed, answers, previous=None):
        (self.root / "evidence/diagnostics.json").write_text(json.dumps({"passed": passed}))
        roles = []

        def ask(context, role, task, validate):
            roles.append(role)
            answer = answers[len(roles) - 1]
            validate(answer)
            return answer
        with tempfile.TemporaryDirectory() as context:
            result = agents.repair(ask, context, self.plan, self.root / "evidence", previous)
        return result, roles

    def test_failure_uses_separate_planner_and_implementer(self):
        changes = [{"path": "mysite/views.py", "reason": "module renamed"}]
        edits = [{"path": "mysite/views.py", "before": "old", "after": "new"}]
        result, roles = self.repair(False, [{"changes": changes}, {"edits": edits}])
        self.assertEqual(["compatibility planner", "implementer"], roles)
        self.assertEqual({"base": BASE, "changes": changes, "edits": edits}, result)
        self.assertEqual((result, []), self.repair(True, [], previous=result))
        with self.assertRaises(m.Blocked):
            self.repair(False, [{"changes": []}])

    def test_clean_candidate_may_need_no_source_edit(self):
        result, roles = self.repair(True, [{"changes": []}])
        self.assertEqual(([], ["compatibility planner"]), (result["edits"], roles))

    def test_proposal_must_select_verified_target(self):
        plan = {"target": {"version": "0.10.0"},
                "audit": [{"resolved": {"ms-identity-python": "0.10.0", "msal": "1.40.0"}}]}
        answer = {"reason": "verified", "packages": [{"name": "msal", "relation": "transitive"}],
                  "updates": [{"manifest": m.MANIFEST, "name": "ms-identity-python", "version": "0.10.0"}]}
        agents.check_proposal(answer, plan)
        for bad in ({"updates": []}, {"updates": [dict(answer["updates"][0], version="9.9.9")]},
                    {"packages": [{"name": "invented", "relation": "direct"}]}):
            with self.subTest(bad=bad), self.assertRaises(m.Blocked):
                agents.check_proposal(dict(answer, **bad), plan)


if __name__ == "__main__":
    unittest.main()
