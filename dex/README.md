# Local identity provider (Dex)

For local development only. `scripts/setup_auth.py` writes two git-ignored files here:

- `config.local.yaml`: Dex configuration with the RiskLens client, its generated secret and three static
  analysts (bcrypt password hashes).
- `local-analysts.txt`: the three generated sign-in emails and passwords (mode 600). Read it locally; do
  not share or commit it.

Any OpenID Connect provider with verified emails and the authorization code flow (PKCE) can replace
Dex in a deployment; see docs/OPERATIONS.md, "Analyst sign-in".
