"""Create .env.replay with a key for the development-only dataset replay merchant.

Never modifies .env. Existing .env.replay files are kept unchanged.
"""

import json
import secrets
from pathlib import Path

MERCHANT = "dataset-replay-dev"
path = Path(__file__).resolve().parents[1] / ".env.replay"
if path.exists():
    print(".env.replay already exists; kept existing settings.")
else:
    keys = {MERCHANT: secrets.token_urlsafe(32)}
    with path.open("x") as file:
        file.write("# Development-only merchants for synthetic dataset replay. Do not commit.\n")
        file.write("DEV_MERCHANT_API_KEYS=" + json.dumps(keys, separators=(",", ":")) + "\n")
        file.write(f"REPLAY_MERCHANT={MERCHANT}\n")
    path.chmod(0o600)
    print(f"Created .env.replay with a random key for {MERCHANT}.")
