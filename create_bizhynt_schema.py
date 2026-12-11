from django.apps import apps
from django.db import connection

if connection.settings_dict["NAME"] != "bizhynt_db":
    raise Exception("Safety check failed: wrong database!")

model_names = [
    "User",
    "DomainType",
    "Team",
    "TeamMember",
    "Lead",
    "LeadAssignmentHistory",
    "Customer",
    "AuditLog",
    "LeadNote",
    "LeadFollowUp",
    "File",
    "FileFolder",
    "FileFolderAssignment",
    "SmBusinessCategory",
    "SmPlatform",
    "SmTermsVersion",
    "SmCustomer",
    "SmContact",
    "SmAddress",
    "SmAccount",
    "SmAccountManager",
    "SmCredentialVersion",
    "SmAuditEvent",
    "SmContract",
]

with connection.cursor() as cursor:
    existing_tables = set(connection.introspection.table_names(cursor))

print("Connected database:", connection.settings_dict["NAME"])

for name in model_names:
    model = apps.get_model("api", name)
    table_name = model._meta.db_table

    if table_name in existing_tables:
        print(f"SKIPPED: {table_name} already exists")
        continue

    print(f"Creating: {table_name}")

    with connection.schema_editor() as schema_editor:
        schema_editor.create_model(model)

    existing_tables.add(table_name)

print("Schema creation process finished.")
