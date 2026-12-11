import os
import sys
import django

# Add backend root directory to Python path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.apps import apps
from django.db import connection

# Safety check: ensure we're connected to the intended TiDB database.
db_name = connection.settings_dict["NAME"]
db_port = str(connection.settings_dict["PORT"])

if db_name != "sales_generator" or db_port != "4000":
    raise RuntimeError(
        f"Unexpected database: {db_name}, port: {db_port}. "
        "Expected sales_generator on port 4000."
    )

app_config = apps.get_app_config("api")
models = list(app_config.get_models())

existing_tables = set(connection.introspection.table_names())

print(f"Connected to: {db_name}")
print(f"Found {len(models)} API models.")

with connection.schema_editor() as schema_editor:
    for model in models:
        table_name = model._meta.db_table

        if table_name in existing_tables:
            print(f"[SKIP] {table_name} already exists")
            continue

        schema_editor.create_model(model)
        existing_tables.add(table_name)

        print(f"[CREATED] {table_name}")

print("\nTable creation process completed.")