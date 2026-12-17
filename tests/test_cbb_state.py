import subprocess
import tempfile
import unittest
from pathlib import Path

from cbb_state import NAME, REF, StateStore
from cryptography.exceptions import InvalidTag


class CbbStateTests(unittest.TestCase):
    def test_local_git_lease_encryption_integrity_and_restoration(self):
        with tempfile.TemporaryDirectory() as t:
            remote = Path(t) / "remote.git"
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)

            def store(n, secret=b"test-only"):
                work = Path(t) / str(n)
                work.mkdir()
                return StateStore(work, "offline/test", "", secret, local_remote=remote)

            a, b = store(1), store(2)
            for s in (a, b):
                root = s.restore()
                for p in (
                    "policy.txt",
                    "openings.sqlite",
                    "sides.sqlite",
                    "teams.json",
                    "receipt.json",
                ):
                    (root / p).write_bytes(b"confidential")
            a.save()
            with self.assertRaises(RuntimeError):
                b.save()
            sealed = subprocess.check_output(
                ["git", "-C", str(remote), "show", REF + ":" + NAME]
            )
            self.assertNotIn(b"confidential", sealed)
            self.assertNotIn(b"teams.json", sealed)
            with self.assertRaises(InvalidTag):
                store(3, b"wrong-key").restore()
            c = store(4)
            root = c.restore()
            self.assertEqual((root / "sides.sqlite").read_bytes(), b"confidential")
            (root / "receipt.json").write_text("next")
            c.save()
            self.assertEqual((store(5).restore() / "receipt.json").read_text(), "next")
            self.assertEqual(
                subprocess.check_output(
                    ["git", "-C", str(remote), "rev-list", "--count", REF]
                ),
                b"1\n",
            )
