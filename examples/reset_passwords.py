"""Give existing accounts new random passwords and print them once.

Use when the passwords printed by seed_demo.py were lost.

    python examples/reset_passwords.py            # every account
    python examples/reset_passwords.py admin      # only the named account(s)
"""

from __future__ import annotations

import secrets
import sys

from surveillance.config import get_settings
from surveillance.core.security import hash_password
from surveillance.db.session import get_connection


def main(usernames: list[str]) -> None:
    conn = get_connection(get_settings().database_url)
    try:
        rows = conn.execute("SELECT username FROM users ORDER BY username").fetchall()
        existing = [row[0] for row in rows]
        targets = usernames or existing
        unknown = sorted(set(targets) - set(existing))
        if unknown:
            sys.exit(f"No such account(s): {', '.join(unknown)}. Existing: {', '.join(existing)}")
        if not targets:
            sys.exit("No accounts in the database. Run examples/seed_demo.py first.")

        print("New passwords (shown once; store them now):")
        for username in targets:
            password = secrets.token_urlsafe(12)
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE username = ?",
                (hash_password(password), username),
            )
            print(f"  {username:<10} {password}")
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    main(sys.argv[1:])
