from django.db import migrations, models


def add_enrichment_columns_to_leads(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        existing_tables = set(connection.introspection.table_names(cursor))
        if 'leads' not in existing_tables:
            return

        columns = {
            col.name
            for col in connection.introspection.get_table_description(cursor, 'leads')
        }
        col_defs = [
            ('enrichment_status', 'VARCHAR(32) NULL DEFAULT NULL', 'VARCHAR(32) NULL'),
            ('enrichment_error', 'VARCHAR(500) NULL DEFAULT NULL', 'VARCHAR(500) NULL'),
            ('enriched_at', 'DATETIME(6) NULL DEFAULT NULL', 'DATETIME NULL'),
        ]
        for col_name, mysql_def, sqlite_def in col_defs:
            if col_name in columns:
                continue
            if connection.vendor == 'mysql':
                cursor.execute(f"ALTER TABLE `leads` ADD COLUMN `{col_name}` {mysql_def}")
            else:
                cursor.execute(f"ALTER TABLE leads ADD COLUMN {col_name} {sqlite_def}")


def remove_enrichment_columns_from_leads(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        existing_tables = set(connection.introspection.table_names(cursor))
        if 'leads' not in existing_tables or connection.vendor != 'mysql':
            return
        columns = {
            col.name
            for col in connection.introspection.get_table_description(cursor, 'leads')
        }
        for col_name in ('enriched_at', 'enrichment_error', 'enrichment_status'):
            if col_name in columns:
                cursor.execute(f"ALTER TABLE `leads` DROP COLUMN `{col_name}`")


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0002_lead_discovery_and_limits'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    add_enrichment_columns_to_leads,
                    reverse_code=remove_enrichment_columns_from_leads,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='lead',
                    name='enrichment_status',
                    field=models.CharField(
                        blank=True, db_column='enrichment_status', max_length=32, null=True
                    ),
                ),
                migrations.AddField(
                    model_name='lead',
                    name='enrichment_error',
                    field=models.CharField(
                        blank=True, db_column='enrichment_error', max_length=500, null=True
                    ),
                ),
                migrations.AddField(
                    model_name='lead',
                    name='enriched_at',
                    field=models.DateTimeField(blank=True, db_column='enriched_at', null=True),
                ),
            ],
        ),
        migrations.AddField(
            model_name='googleapiusagelog',
            name='error_message',
            field=models.CharField(
                blank=True, db_column='error_message', max_length=500, null=True
            ),
        ),
    ]
