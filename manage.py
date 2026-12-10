"""Verify or snapshot a live EdgePulse SQLite database."""

import argparse
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parent


def connect_existing(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def require_integrity(connection):
    result = connection.execute("PRAGMA integrity_check").fetchall()
    if result != [("ok",)]:
        raise ValueError(f"SQLite integrity check returned {result}")


def backup(source, target):
    with target.open("xb"):
        pass
    try:
        backup_database = sqlite3.connect(target)
        try:
            source.backup(backup_database, pages=128)
            require_integrity(backup_database)
        finally:
            backup_database.close()
    except Exception:
        target.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "edgepulse.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    snapshot = commands.add_parser("backup")
    snapshot.add_argument("target", type=Path)
    args = parser.parse_args()
    try:
        connection = connect_existing(args.db)
        try:
            require_integrity(connection)
            if args.command == "backup":
                backup(connection, args.target)
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print("SQLite integrity check: OK")
    if args.command == "backup":
        print(f"Backup: {args.target.resolve()}")


if __name__ == "__main__":
    main()
