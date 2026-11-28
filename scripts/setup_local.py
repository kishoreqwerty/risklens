"""Generate local credentials once without overwriting an existing environment."""

import json
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
env = root / ".env"
if env.exists():
    print(".env already exists; kept existing settings.")
else:
    password = secrets.token_hex(24)
    keys = {name: secrets.token_urlsafe(32) for name in ["demo-merchant-a", "demo-merchant-b"]}
    content = (
        "\n".join(
            [
                f"POSTGRES_PASSWORD={password}",
                f"DATABASE_URL=postgresql://risklens:{password}@db:5432/risklens",
                "MERCHANT_API_KEYS=" + json.dumps(keys, separators=(",", ":")),
                "RULES_PATH=config/rules.json",
                "API_PORT=8000",
                "API_BASE_URL=http://127.0.0.1:8000",
                "SIMULATOR_MERCHANT=demo-merchant-a",
                "SIMULATOR_ACCOUNT_COUNT=20",
                "SIMULATOR_COUNT=30",
            ]
        )
        + "\n"
    )
    with env.open("x") as file:
        file.write(content)
    env.chmod(0o600)
    print("Created .env with random local credentials.")
