"""Offline NBA publisher checks. No token, network, or project Git refs are used."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BRANCH = "nba-team-stats-data"
DATA = Path("nba-team-stats")
LATEST = DATA / "v1/latest.json"
SPEC = importlib.util.spec_from_file_location("publish_nba_stats", ROOT / "action/scripts/publish_nba_stats.py")
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)


class NBAStatsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.output = self.work / "data"
        self.payload = {"teamCount": 30, "modelInputs": {"games": {}}}

    def write(self, content):
        # The real Node finalizer validates the complete league and writes once.
        def finish(command, **kwargs):
            self.assertEqual(command[:2], ["node", self.work / "finishSnapshot.mjs"])
            self.assertTrue(kwargs["check"])
            self.assertIn("updatedAt", json.loads(kwargs["input"]))
            command[2].write_bytes(content)
        with patch.object(publisher.subprocess, "run", side_effect=finish):
            publisher.publish(self.work, self.output, self.payload)

    def test_replaces_legacy_files_without_touching_other_publishers(self):
        legacy = self.output / DATA / "2026-27/unused.json"
        other = self.output / "nba-injuries/latest.json"
        for path in [legacy, other]:
            path.parent.mkdir(parents=True)
            path.write_text("old")
        for day in (1, 2):
            self.write(json.dumps({"day": day}).encode())
            files = [path.relative_to(self.output) for path in (self.output / DATA).rglob("*") if path.is_file()]
            self.assertEqual(files, [LATEST])
            self.assertEqual(json.loads((self.output / LATEST).read_text()), {"day": day})
            self.assertEqual(other.read_text(), "old")

    def test_bad_output_cannot_replace_previous_generation(self):
        self.write(b'{"day":1}')
        for content in [b"", b"z" * 101]:
            with patch.object(publisher, "MAX_BYTES", 100), self.assertRaises(ValueError):
                self.write(content)
        with patch.object(publisher.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "node")), \
                self.assertRaises(subprocess.CalledProcessError):
            publisher.publish(self.work, self.output, self.payload)
        with self.assertRaises(ValueError):
            publisher.publish(self.work, self.output, {**self.payload, "invalid": float("nan")})
        self.assertEqual((self.output / LATEST).read_bytes(), b'{"day":1}')
        self.assertEqual(list(self.output.iterdir()), [self.output / DATA])

    def test_two_local_generations_have_one_file_and_one_reachable_commit(self):
        # Exercise the actual snapshot helper against a disposable bare repo.
        # Forbid all network protocols, including if URL rewriting ever changes.
        remote = self.work / "bare.git"
        env = {
            "PATH": os.environ["PATH"], "HOME": str(self.work), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url." + remote.as_uri() + ".insteadOf",
            "GIT_CONFIG_VALUE_0": "https://x-access-token:dummy@github.com/fixture/standin.git",
            "GITHUB_REPOSITORY": "fixture/standin", "GITHUB_WORKSPACE": str(self.work), "GH_TOKEN": "dummy",
        }

        def run(*args):
            return subprocess.check_output(args, env=env, cwd=self.work, text=True).strip()

        def snapshot(command):
            run(sys.executable, str(ROOT / "scripts/snapshot_git.py"), command,
                "--branch", BRANCH, "--path", str(DATA))

        run("git", "init", "--quiet", "--bare", "-b", BRANCH, str(remote))
        for day in (1, 2):
            env["RUNNER_TEMP"] = str(self.work / f"runner-{day}")
            snapshot("restore")
            self.write(json.dumps({"day": day}).encode())
            snapshot("publish")
            self.assertEqual(run("git", "-C", remote, "rev-list", "--count", BRANCH), "1")
            self.assertEqual(run("git", "-C", remote, "ls-tree", "-r", "--name-only", BRANCH), str(LATEST))
            self.assertEqual(json.loads(run("git", "-C", remote, "show", f"{BRANCH}:{LATEST}")), {"day": day})


if __name__ == "__main__":
    unittest.main()
