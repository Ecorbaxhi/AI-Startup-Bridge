import argparse
import csv
import re
import secrets
import sys
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from app.auth import hash_password
from app.database import SessionLocal
from app.invitations import new_invitation, send_invitation, validate_email_settings
from app.models import Invitation, User


def read_accounts(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        if not reader.fieldnames or set(reader.fieldnames) != {"email", "role"}:
            raise ValueError("CSV must have exactly two columns: email,role")
        accounts = []
        seen = set()
        for line, row in enumerate(reader, 2):
            email = (row.get("email") or "").strip().lower()
            role = (row.get("role") or "").strip().lower()
            if None in row or not re.fullmatch(r"[^\s@,]+@[^\s@,]+\.[^\s@,]+", email) or len(email) > 255:
                raise ValueError(f"Invalid email or CSV format on line {line}.")
            if role not in {"student", "startup", "admin"}:
                raise ValueError(f"Invalid role on line {line}; use student, startup, or admin.")
            if email in seen:
                raise ValueError(f"Duplicate email on line {line}.")
            seen.add(email)
            accounts.append((email, role))
    if not accounts:
        raise ValueError("CSV contains no accounts.")
    return accounts


def invite_accounts(accounts):
    validate_email_settings()
    failures = 0
    with SessionLocal() as db:
        for email, role in accounts:
            user = db.scalar(select(User).where(User.email == email))
            if user:
                invitation = db.get(Invitation, user.id)
                if user.role != role or not invitation:
                    print(f"Skipped {email}: existing account is active or has a different role.", file=sys.stderr)
                    failures += 1
                    continue
            else:
                user = User(email=email, role=role, password_hash=hash_password(secrets.token_urlsafe(32)))
                db.add(user)
                db.flush()
                invitation = Invitation(user_id=user.id)
                db.add(invitation)
            token, invitation.token_hash, invitation.expires_at = new_invitation()
            try:
                db.commit()
            except StaleDataError:
                db.rollback()
                print(f"Skipped {email}: invitation was already used; no email sent.", file=sys.stderr)
                failures += 1
                continue
            try:
                send_invitation(email, token)
            except httpx.HTTPError as exc:
                print(f"Email failed for {email}: {type(exc).__name__}. Retry this account with the same command.", file=sys.stderr)
                failures += 1
                continue
            print(f"Invitation submitted to Resend for {email} ({role}).")
    return failures


def main():
    parser = argparse.ArgumentParser(description="Preview or send account invitations from a CSV file.")
    parser.add_argument("csv_file", type=Path)
    parser.add_argument("--send", action="store_true", help="Create pending accounts and send invitations")
    args = parser.parse_args()
    try:
        accounts = read_accounts(args.csv_file)
        if not args.send:
            for role in ("student", "startup", "admin"):
                print(f"{role}: {sum(account_role == role for _, account_role in accounts)}")
            print("Preview only; add --send to create accounts and send invitations.")
            return 0
        failures = invite_accounts(accounts)
        if failures:
            print(f"{failures} account(s) were skipped or failed.", file=sys.stderr)
            return 1
        return 0
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
