"""Authenticated, encrypted single-snapshot storage for ephemeral Actions runners."""

import base64
import io
import os
import subprocess
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

REF = "refs/heads/cbb-first-quote-state-v1"
NAME = "sealed.bin"
MAGIC = b"CBB_STATE_V1\x00"


def key_material():
    # Dedicated secret preferred. Existing installations can bootstrap without
    # changing settings. Any rotation must reseal with the previous key first.
    secret = os.environ.get("CBB_STATE_KEY")
    if secret:
        if len(secret) < 32:
            raise ValueError("CBB_STATE_KEY must be a long random secret")
        return secret.encode()
    app = os.environ["PUSHOVER_APP_TOKEN"]
    user = os.environ["PUSHOVER_USER_KEY"]
    if not app or not user:
        raise ValueError("Missing alert credentials")
    return (app + "\0" + user).encode()


def cipher(secret, salt, scope):
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=MAGIC + scope.encode()
    ).derive(secret)
    return AESGCM(key)


def seal(root, secret, scope):
    data = io.BytesIO()
    with zipfile.ZipFile(
        data, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3
    ) as z:
        for path in sorted(root.iterdir()):
            if (
                not path.is_file()
                or path.is_symlink()
                or path.name.endswith(("-wal", "-shm", "-journal"))
            ):
                raise ValueError("Unclosed or unexpected model state file")
            z.write(path, path.name)
    salt, nonce = os.urandom(16), os.urandom(12)
    return (
        MAGIC
        + salt
        + nonce
        + cipher(secret, salt, scope).encrypt(nonce, data.getvalue(), MAGIC)
    )


def unseal(payload, root, secret, scope):
    if not payload.startswith(MAGIC) or any(root.iterdir()):
        raise ValueError("Invalid model state or target directory")
    raw = payload[len(MAGIC) :]
    packed = cipher(secret, raw[:16], scope).decrypt(raw[16:28], raw[28:], MAGIC)
    with zipfile.ZipFile(io.BytesIO(packed)) as z:
        for item in z.infolist():
            if Path(item.filename).name != item.filename or item.filename in (
                ".",
                "..",
            ):
                raise ValueError("Unexpected state path")
            with (root / item.filename).open("xb") as dest:
                dest.write(z.read(item))
    if not {"policy.txt", "openings.sqlite", "receipt.json"} <= {
        p.name for p in root.iterdir()
    }:
        raise ValueError("Incomplete saved state")


class StateStore:
    """CAS on a dedicated generated data branch. Never check out its contents."""

    def __init__(self, work, repo, token, secret, *, local_remote=None):
        self.root = Path(work) / "state"
        self.root.mkdir()
        self.gitdir = Path(work) / "store"
        self.gitdir.mkdir()
        self.secret, self.scope = secret, repo
        self.env = dict(
            PATH=os.environ["PATH"],
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="rtmpro-snapshot-bot",
            GIT_COMMITTER_NAME="rtmpro-snapshot-bot",
            GIT_COMMITTER_EMAIL="41898282+github-actions[bot]@users.noreply.github.com",
            GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com",
        )
        if local_remote is None:
            if not token:
                raise ValueError("Missing state token")
            auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
            self.env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + auth,
            )
            remote = "https://github.com/" + repo + ".git"
        else:
            remote = str(Path(local_remote).resolve())
        self.git("init", "-q")
        self.git("remote", "add", "origin", remote)
        self.old = None

    def git(self, *args, data=None):
        proc = subprocess.run(
            ["git", *args],
            cwd=self.gitdir,
            env=self.env,
            capture_output=True,
            input=data,
            timeout=30,
        )
        if proc.returncode:
            raise RuntimeError("CBB state Git operation failed: " + args[0])
        return proc.stdout

    def restore(self):
        entries = self.git("ls-remote", "--refs", "origin", REF).decode().splitlines()
        if not entries:
            self.old = ""
            return self.root
        self.git("fetch", "--depth=1", "--no-tags", "origin", REF)
        self.old = self.git("rev-parse", "FETCH_HEAD").decode().strip()
        if self.git("ls-tree", "--name-only", self.old).decode().splitlines() != [NAME]:
            raise ValueError("Unexpected state branch contents")
        unseal(
            self.git("cat-file", "blob", self.old + ":" + NAME),
            self.root,
            self.secret,
            self.scope,
        )
        return self.root

    def save(self):
        if self.old is None:
            raise RuntimeError("Restore prior state before saving")
        body = seal(self.root, self.secret, self.scope)
        if len(body) >= 95_000_000:
            raise ValueError("CBB state approaching Git object limit")
        blob = self.git("hash-object", "-w", "--stdin", data=body).decode().strip()
        tree = (
            self.git("mktree", data=f"100644 blob {blob}\t{NAME}\n".encode())
            .decode()
            .strip()
        )
        # Like the odds snapshot, keep one reachable root and require an exact lease.
        sha = (
            self.git("commit-tree", tree, "-m", "Sealed CBB first-quote state")
            .decode()
            .strip()
        )
        self.git(
            "push",
            "--force-with-lease=" + REF + ":" + self.old,
            "origin",
            sha + ":" + REF,
        )
        self.old = sha
