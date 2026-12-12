from django.db import migrations, models
import django.db.models.deletion


def add_google_place_id_to_leads(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        existing_tables = set(connection.introspection.table_names(cursor))
        if 'leads' not in existing_tables:
            return

        columns = {
            col.name
            for col in connection.introspection.get_table_description(cursor, 'leads')
        }
        if 'google_place_id' not in columns:
            if connection.vendor == 'mysql':
                cursor.execute(
                    "ALTER TABLE `leads` "
                    "ADD COLUMN `google_place_id` VARCHAR(255) NULL DEFAULT NULL AFTER `imported_from`"
                )
            else:
                cursor.execute(
                    "ALTER TABLE leads ADD COLUMN google_place_id VARCHAR(255) NULL"
                )

        constraints = connection.introspection.get_constraints(cursor, 'leads')
        if 'idx_leads_assigned_place' not in constraints:
            if connection.vendor == 'mysql':
                cursor.execute(
                    "ALTER TABLE `leads` ADD INDEX `idx_leads_assigned_place` (`assigned_to_id`, `google_place_id`)"
                )
            else:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_leads_assigned_place ON leads (assigned_to_id, google_place_id)"
                )
        if 'idx_leads_created_place' not in constraints:
            if connection.vendor == 'mysql':
                cursor.execute(
                    "ALTER TABLE `leads` ADD INDEX `idx_leads_created_place` (`created_by`, `google_place_id`)"
                )
            else:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_leads_created_place ON leads (created_by, google_place_id)"
                )


def remove_google_place_id_from_leads(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        existing_tables = set(connection.introspection.table_names(cursor))
        if 'leads' not in existing_tables:
            return

        constraints = connection.introspection.get_constraints(cursor, 'leads')
        if connection.vendor == 'mysql':
            for idx_name in ('idx_leads_assigned_place', 'idx_leads_created_place'):
                if idx_name in constraints:
                    cursor.execute(f"ALTER TABLE `leads` DROP INDEX `{idx_name}`")
            columns = {
                col.name
                for col in connection.introspection.get_table_description(cursor, 'leads')
            }
            if 'google_place_id' in columns:
                cursor.execute("ALTER TABLE `leads` DROP COLUMN `google_place_id`")


def backfill_lead_limits(apps, schema_editor):
    LeadLimitSettings = apps.get_model('api', 'LeadLimitSettings')
    UserLeadLimit = apps.get_model('api', 'UserLeadLimit')
    User = apps.get_model('api', 'User')

    settings_obj, _ = LeadLimitSettings.objects.get_or_create(
        id=1,
        defaults={'default_weekly_limit': 15},
    )
    default_limit = settings_obj.default_weekly_limit

    connection = schema_editor.connection
    with connection.cursor() as cursor:
        if 'users' not in set(connection.introspection.table_names(cursor)):
            return

    existing_user_ids = set(UserLeadLimit.objects.values_list('user_id', flat=True))
    to_create = [
        UserLeadLimit(user_id=uid, weekly_limit=default_limit)
        for uid in User.objects.values_list('id', flat=True)
        if uid not in existing_user_ids
    ]
    if to_create:
        UserLeadLimit.objects.bulk_create(to_create, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0001_initial'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    add_google_place_id_to_leads,
                    reverse_code=remove_google_place_id_from_leads,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='lead',
                    name='google_place_id',
                    field=models.CharField(
                        blank=True, db_column='google_place_id', max_length=255, null=True
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name='LeadLimitSettings',
            fields=[
                ('id', models.AutoField(primary_key=True, serialize=False)),
                (
                    'default_weekly_limit',
                    models.PositiveIntegerField(db_column='default_weekly_limit', default=15),
                ),
                ('updated_at', models.DateTimeField(auto_now=True, db_column='updated_at')),
                (
                    'updated_by',
                    models.ForeignKey(
                        blank=True,
                        db_column='updated_by_id',
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='lead_limit_settings_updates',
                        to='api.user',
                    ),
                ),
            ],
            options={
                'db_table': 'lead_limit_settings',
                'managed': True,
            },
        ),
        migrations.CreateModel(
            name='GoogleApiUsageLog',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('endpoint_type', models.CharField(db_column='endpoint_type', max_length=32)),
                ('sku_tier', models.CharField(db_column='sku_tier', max_length=32)),
                ('field_mask', models.TextField(blank=True, db_column='field_mask', null=True)),
                ('place_id', models.CharField(blank=True, db_column='place_id', max_length=255, null=True)),
                ('query_summary', models.CharField(blank=True, db_column='query_summary', max_length=500, null=True)),
                ('results_count', models.PositiveIntegerField(db_column='results_count', default=0)),
                ('http_status', models.PositiveIntegerField(db_column='http_status', default=200)),
                ('success', models.BooleanField(db_column='success', default=True)),
                (
                    'estimated_cost_usd',
                    models.DecimalField(
                        db_column='estimated_cost_usd', decimal_places=6, default=0, max_digits=10
                    ),
                ),
                ('created_at', models.DateTimeField(auto_now_add=True, db_column='created_at')),
                (
                    'user',
                    models.ForeignKey(
                        blank=True,
                        db_column='user_id',
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='google_api_logs',
                        to='api.user',
                    ),
                ),
            ],
            options={
                'db_table': 'google_api_usage_logs',
                'managed': True,
                'indexes': [
                    models.Index(fields=['created_at'], name='idx_gaul_created_at'),
                    models.Index(fields=['endpoint_type', 'sku_tier'], name='idx_gaul_endpoint_sku'),
                ],
            },
        ),
        migrations.CreateModel(
            name='UserLeadLimit',
            fields=[
                ('id', models.AutoField(primary_key=True, serialize=False)),
                ('weekly_limit', models.PositiveIntegerField(db_column='weekly_limit', default=15)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_column='created_at')),
                ('updated_at', models.DateTimeField(auto_now=True, db_column='updated_at')),
                (
                    'updated_by',
                    models.ForeignKey(
                        blank=True,
                        db_column='updated_by_id',
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='user_lead_limit_updates',
                        to='api.user',
                    ),
                ),
                (
                    'user',
                    models.OneToOneField(
                        db_column='user_id',
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='lead_limit',
                        to='api.user',
                    ),
                ),
            ],
            options={
                'db_table': 'user_lead_limits',
                'managed': True,
                'indexes': [
                    models.Index(fields=['weekly_limit'], name='idx_ull_weekly_limit'),
                ],
            },
        ),
        migrations.CreateModel(
            name='WeeklyLeadUsage',
            fields=[
                ('id', models.AutoField(primary_key=True, serialize=False)),
                ('week_start_date', models.DateField(db_column='week_start_date')),
                ('used_count', models.PositiveIntegerField(db_column='used_count', default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_column='created_at')),
                ('updated_at', models.DateTimeField(auto_now=True, db_column='updated_at')),
                (
                    'user',
                    models.ForeignKey(
                        db_column='user_id',
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='weekly_lead_usages',
                        to='api.user',
                    ),
                ),
            ],
            options={
                'db_table': 'weekly_lead_usage',
                'managed': True,
                'indexes': [
                    models.Index(fields=['week_start_date', 'used_count'], name='idx_wlu_week_used'),
                ],
                'constraints': [
                    models.UniqueConstraint(fields=('user', 'week_start_date'), name='uq_wlu_user_week'),
                ],
            },
        ),
        migrations.RunPython(backfill_lead_limits, reverse_code=migrations.RunPython.noop),
    ]
