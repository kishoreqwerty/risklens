"""Reject common accidental secret/private-file additions before a commit."""

import re
import subprocess
from pathlib import PurePosixPath

names = (
    subprocess.check_output(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"])
    .decode()
    .split("\0")
)
blocked = []
secret = re.compile(
    rb"(?:sk-(?:proj-)?[A-Za-z0-9_-]{24,}|AKIA[0-9A-Z]{16}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)
for name in filter(None, names):
    path = PurePosixPath(name)
    private = any(part in {".claude", "local-only", "prompts-local", ".venv"} for part in path.parts)
    private = private or path.name in {"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"}
    private = private or (path.name.startswith(".env") and path.name != ".env.example")
    content = subprocess.check_output(["git", "show", ":" + name])
    if private or secret.search(content):
        blocked.append(name)
if blocked:
    print("Review staged private files or likely credentials:")
    print("\n".join(blocked))
    raise SystemExit(1)
print("Staged-file check passed.")
