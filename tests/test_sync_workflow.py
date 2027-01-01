import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/sync-events.yml"
BOT = "github-actions[bot]"

# Answers the runs query with 1 only for the commit in $DEPLOYED_SHA
FAKE_GH = """#!/usr/bin/env bash
[[ "$2" == *"head_sha=$DEPLOYED_SHA&status=success"* ]] && echo 1 || echo 0
"""


class DeployedCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        gh = self.root / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(0o755)
        steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["sync"]["steps"]
        self.script = next(step["run"] for step in steps if step.get("id") == "deployed")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, author, message):
        self.git("-c", f"user.name={author}", "-c", "user.email=test@example.com",
                 "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def deployed(self, deployed_sha):
        output = self.root / "output"
        output.write_text("", encoding="utf-8")
        env = os.environ | {
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": "example/site",
            "DEPLOYED_SHA": deployed_sha,
        }
        subprocess.run(["bash", "-e", "-c", self.script], cwd=self.repo, env=env,
                       check=True, capture_output=True)
        return output.read_text(encoding="utf-8").strip()

    def test_image_commit_counts_as_deployed_with_its_parent(self):
        self.commit("Ada", "Older")
        parent = self.commit("Ada", "Add event")
        self.commit(BOT, "Regenerate event images")
        self.assertEqual(self.deployed(parent), "deployed=true")
        self.assertEqual(self.deployed("none"), "deployed=false")

    def test_other_commits_need_their_own_deploy(self):
        parent = self.commit("Ada", "Add event")
        for author, message in (("Ada", "Edit event"), (BOT, "Sync events to OCG")):
            head = self.commit(author, message)
            with self.subTest(message=message):
                self.assertEqual(self.deployed(head), "deployed=true")
                self.assertEqual(self.deployed(parent), "deployed=false")
            parent = head


if __name__ == "__main__":
    unittest.main()
