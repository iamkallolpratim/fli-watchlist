"""
Give every watchlist entry without a `user_id` an owner.

For each distinct `notify_email` on ownerless entries, find or create the user
with that (lowercased) email, then set `user_id` – and normalise
`notify_email` to the account email – on those entries.

Idempotent: entries that already have a `user_id` are never touched.

    .venv/bin/python scripts/migrate_watchlist_owners.py --dry-run
    .venv/bin/python scripts/migrate_watchlist_owners.py
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.mongo import USERS, WATCHLIST, create_indexes, database  # noqa: E402
from app.services.users import find_or_create_by_email  # noqa: E402

OWNERLESS = {"$or": [{"user_id": {"$exists": False}}, {"user_id": None}]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    args = parser.parse_args()

    db = database
    if not args.dry_run:
        create_indexes(db)  # the unique users.email index must exist before upserting

    raw_emails = db[WATCHLIST].distinct("notify_email", OWNERLESS)
    by_email: dict[str, list[str]] = {}
    for raw in raw_emails:
        if isinstance(raw, str) and raw.strip():
            by_email.setdefault(raw.strip().lower(), []).append(raw)

    total_ownerless = db[WATCHLIST].count_documents(OWNERLESS)
    prefix = "[dry-run] " if args.dry_run else ""
    print(f"{prefix}Entries without user_id: {total_ownerless}")

    users_created = users_reused = entries_updated = 0
    for email, raws in sorted(by_email.items()):
        query = {**OWNERLESS, "notify_email": {"$in": raws}}
        n = db[WATCHLIST].count_documents(query)
        existing = db[USERS].find_one({"email": email}, {"_id": 1})
        if args.dry_run:
            action = "reuse user" if existing else "create user"
            print(f"{prefix}{email}: {n} entries → {action}")
            users_reused += bool(existing)
            users_created += not existing
            entries_updated += n
            continue
        user_id, created = find_or_create_by_email(db, email)
        res = db[WATCHLIST].update_many(query, {"$set": {"user_id": user_id, "notify_email": email}})
        users_created += created
        users_reused += not created
        entries_updated += res.modified_count
        print(f"{email}: {res.modified_count} entries → user {user_id} ({'created' if created else 'existing'})")

    left = total_ownerless - entries_updated
    print(
        f"{prefix}Summary: users created={users_created}, users reused={users_reused}, "
        f"entries {'to update' if args.dry_run else 'updated'}={entries_updated}, "
        f"left without owner (no usable notify_email)={left}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
