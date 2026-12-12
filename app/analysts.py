"""Manage analyst memberships (who may act for which merchant, and with which role).

    python -m app.analysts grant  --email ana@example.com --merchant demo-merchant-a --role analyst
    python -m app.analysts revoke --email ana@example.com --merchant demo-merchant-a
    python -m app.analysts list

Identity is (issuer, verified email); the issuer defaults to OIDC_ISSUER. Every grant and revocation
is appended to analyst_membership_events with the operator recorded in --actor (default: the OS user).
Revoking a membership takes effect on the analyst's next request; it does not end their session.
"""

import argparse
import getpass
import json

from app import auth
from app.database import connect
from app.settings import Settings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["grant", "revoke", "list"])
    parser.add_argument("--email")
    parser.add_argument("--merchant")
    parser.add_argument("--role", choices=auth.ROLES)
    parser.add_argument("--issuer")
    parser.add_argument("--actor", default=None)
    args = parser.parse_args(argv)
    settings = Settings()
    issuer = (args.issuer or settings.oidc_issuer or "").rstrip("/")
    actor = f"operator:{args.actor or getpass.getuser()}"
    with connect(settings) as connection:
        if args.command == "list":
            rows = connection.execute("SELECT issuer, email, merchant_id, role, granted_at, granted_by "
                                      "FROM analyst_memberships ORDER BY issuer, email, merchant_id").fetchall()
            print(json.dumps([dict(r) for r in rows], indent=2, default=str))
            return
        if not (issuer and args.email and args.merchant):
            raise SystemExit("--email, --merchant and an issuer (--issuer or OIDC_ISSUER) are required")
        if args.merchant not in settings.merchant_api_keys:
            raise SystemExit(f"Unknown merchant {args.merchant!r}")
        if args.command == "grant":
            if not args.role:
                raise SystemExit("--role is required for grant")
            auth.grant(connection, issuer=issuer, email=args.email, merchant_id=args.merchant, role=args.role,
                       actor=actor)
            print(json.dumps({"granted": {"email": args.email.lower(), "merchant": args.merchant, "role": args.role}}))
        else:
            print(json.dumps({"revoked": auth.revoke(connection, issuer=issuer, email=args.email,
                                                     merchant_id=args.merchant, actor=actor)}))


if __name__ == "__main__":
    main()
