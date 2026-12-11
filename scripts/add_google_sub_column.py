"""
Safely add (or roll back) the nullable, unique `google_sub` column on `users`
in `bizhynt_db` without modifying or dropping existing data or constraints.

Usage:
    python scripts/add_google_sub_column.py
    python scripts/add_google_sub_column.py --rollback
"""

import argparse
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db import connection  # noqa: E402


INDEX_NAME = "users_google_sub_uniq"
COLUMN_NAME = "google_sub"


def _assert_target_db():
    db_name = connection.settings_dict.get("NAME")
    if db_name != "bizhynt_db":
        raise RuntimeError(
            f"Safety check failed: connected to '{db_name}', expected 'bizhynt_db'."
        )


def _column_exists(cursor) -> bool:
    cursor.execute("SHOW COLUMNS FROM `users` LIKE %s", [COLUMN_NAME])
    return cursor.fetchone() is not None


def _index_exists(cursor) -> bool:
    cursor.execute("SHOW INDEX FROM `users` WHERE Key_name = %s", [INDEX_NAME])
    return cursor.fetchone() is not None


def apply_change():
    _assert_target_db()
    with connection.cursor() as cursor:
        if not _column_exists(cursor):
            print(f"Adding column `{COLUMN_NAME}` to `users` in bizhynt_db...")
            cursor.execute(
                "ALTER TABLE `users` "
                "ADD COLUMN `google_sub` VARCHAR(255) NULL DEFAULT NULL AFTER `email`"
            )
            print(f"Added column `{COLUMN_NAME}`.")
        else:
            print(f"SKIPPED: column `{COLUMN_NAME}` already exists.")

        if not _index_exists(cursor):
            print(f"Adding unique index `{INDEX_NAME}` on `users`.`{COLUMN_NAME}`...")
            cursor.execute(
                f"ALTER TABLE `users` ADD UNIQUE KEY `{INDEX_NAME}` (`{COLUMN_NAME}`)"
            )
            print(f"Added unique index `{INDEX_NAME}`.")
        else:
            print(f"SKIPPED: unique index `{INDEX_NAME}` already exists.")


def rollback_change():
    _assert_target_db()
    with connection.cursor() as cursor:
        if _index_exists(cursor):
            print(f"Dropping unique index `{INDEX_NAME}` from `users`...")
            cursor.execute(f"ALTER TABLE `users` DROP INDEX `{INDEX_NAME}`")
            print(f"Dropped unique index `{INDEX_NAME}`.")
        else:
            print(f"SKIPPED: unique index `{INDEX_NAME}` does not exist.")

        if _column_exists(cursor):
            print(f"Dropping column `{COLUMN_NAME}` from `users`...")
            cursor.execute(f"ALTER TABLE `users` DROP COLUMN `{COLUMN_NAME}`")
            print(f"Dropped column `{COLUMN_NAME}`.")
        else:
            print(f"SKIPPED: column `{COLUMN_NAME}` does not exist.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manage google_sub column on users table.")
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="Remove the unique index and google_sub column.",
    )
    args = parser.parse_args()

    if args.rollback:
        rollback_change()
    else:
        apply_change()
