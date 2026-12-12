"""
Idempotently apply (or roll back) schema changes for Lead Discovery, Weekly Limits,
and Google API Usage Logs in `bizhynt_db`.

Usage:
    python scripts/add_lead_discovery_schema.py
"""

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402


def main():
    db_name = connection.settings_dict.get("NAME")
    if db_name != "bizhynt_db":
        raise RuntimeError(
            f"Safety check failed: connected to '{db_name}', expected 'bizhynt_db'."
        )
    print("Applying Django migrations on bizhynt_db (api 0002)...")
    call_command("migrate", "api", "0002", fake_initial=True)
    print("Schema update completed successfully.")


if __name__ == "__main__":
    main()
