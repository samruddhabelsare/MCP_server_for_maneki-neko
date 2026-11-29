"""Set a staff credential from a trusted operator terminal."""
from __future__ import annotations

import argparse
import getpass
import re
import sys
from typing import Any, cast
from uuid import uuid4

from maneki.db import get_db
from maneki.services.staff_passwords import hash_staff_pin


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--restaurant", help="Restaurant code")
    target.add_argument("--replace-demo-hash", help=argparse.SUPPRESS)
    parser.add_argument("--username")
    parser.add_argument("--role", choices=["admin", "kds", "bot_manager"], help="Role to use when creating an account")
    parser.add_argument("--read-stdin", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.restaurant and not args.username:
        parser.error("--restaurant requires --username.")
    if args.replace_demo_hash and not re.fullmatch(r"[0-9a-f]{64}", args.replace_demo_hash):
        parser.error("The expected demo hash has an invalid format.")

    db = get_db()
    credentials = db.table("restaurant_credentials")
    if args.replace_demo_hash:
        matches = cast(list[dict[str, Any]], credentials.select("id,restaurant_id,username,pin_hash,role")
                       .eq("role", "admin").eq("pin_hash", args.replace_demo_hash).limit(2).execute().data)
        if len(matches) != 1:
            sys.exit("Expected exactly one admin account matching the demo credential.")
        current = matches[0]
        restaurants = (db.table("restaurants").select("id,code").eq("id", current["restaurant_id"])
                       .limit(1).execute().data)
    else:
        restaurants = (db.table("restaurants").select("id,code").eq("code", args.restaurant.upper())
                       .limit(1).execute().data)
        current = None

    if not restaurants:
        sys.exit("Restaurant was not found.")
    restaurant = cast(dict[str, Any], restaurants[0])
    if not args.replace_demo_hash:
        matches = (credentials.select("id,restaurant_id,username,pin_hash,role").eq("restaurant_id", restaurant["id"])
                   .eq("username", args.username.lower()).limit(1).execute().data)
        current = cast(dict[str, Any], matches[0]) if matches else None
        if not current and not args.role:
            sys.exit("Supply --role to create the staff account.")
        if current and args.role and current["role"] != args.role:
            sys.exit("The selected account has a different role.")

    pin = sys.stdin.readline().rstrip("\r\n") if args.read_stdin else getpass.getpass("New staff passphrase: ")
    if len(pin) < 12 or len(pin) > 128 or pin != pin.strip():
        sys.exit("Use 12 to 128 characters with no leading or trailing spaces.")
    if not args.read_stdin and pin != getpass.getpass("Confirm staff passphrase: "):
        sys.exit("The passphrases do not match.")

    # A new ID invalidates existing signed staff sessions for this account.
    values = {"id": str(uuid4()), "pin_hash": hash_staff_pin(pin)}
    if current:
        result = (credentials.update(values).eq("id", current["id"])
                  .eq("pin_hash", current["pin_hash"]).execute().data)
        username = current["username"]
    else:
        username = args.username.lower()
        result = credentials.insert({
            **values, "restaurant_id": restaurant["id"], "username": username, "role": args.role,
        }).execute().data
    if not result:
        sys.exit("The account changed before the credential was saved. Check the current account and retry.")
    print(f"Credential saved for {restaurant['code']} / {username}. Existing sessions for this account are invalid.")


if __name__ == "__main__":
    main()
