import os
import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection


@pytest.fixture(scope='session')
def django_db_setup(django_db_blocker):
    """
    When running tests with config.test_settings (SQLite), create an isolated
    ephemeral test database with all managed=False legacy tables plus Django
    migrations so tests run offline without mutating production TiDB Cloud.
    """
    if connection.settings_dict.get('ENGINE') != 'django.db.backends.sqlite3':
        with django_db_blocker.unblock():
            yield
        return

    db_path = connection.settings_dict.get('NAME')
    if db_path and db_path != ':memory:' and os.path.exists(db_path):
        os.remove(db_path)

    with django_db_blocker.unblock():
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA journal_mode=WAL;')
            cursor.execute('PRAGMA busy_timeout=30000;')
        existing_tables = set(connection.introspection.table_names())
        with connection.schema_editor() as schema_editor:
            for model in apps.get_app_config('api').get_models():
                if not model._meta.managed and model._meta.db_table not in existing_tables:
                    schema_editor.create_model(model)
                    existing_tables.add(model._meta.db_table)

        call_command('migrate', verbosity=0)

        from django.conf import settings
        from api.helpers import hash_password
        from api.models import DomainType, User

        sa_email = (getattr(settings, 'SUPER_ADMIN_EMAIL', '') or 'superadmin_test@bizhynt.local').strip().lower()
        sa_password = getattr(settings, 'SUPER_ADMIN_PASSWORD', '') or 'Admin@12345'
        sa_name = getattr(settings, 'SUPER_ADMIN_NAME', '') or 'Super Admin'

        super_admin, _ = User.objects.get_or_create(
            email=sa_email,
            defaults={
                'name': sa_name,
                'password': hash_password(sa_password),
                'role': 'super_admin',
                'is_active': True,
            },
        )
        User.objects.get_or_create(
            email='leaduser_test@bizhynt.local',
            defaults={
                'name': 'Lead User',
                'password': hash_password('User@12345'),
                'role': 'lead_user',
                'is_active': True,
                'created_by': super_admin,
            },
        )
        DomainType.objects.get_or_create(
            name='Technology',
            defaults={
                'description': 'Default test domain',
                'is_active': True,
                'created_by': super_admin,
            },
        )

    yield

    connection.close()
    if db_path and db_path != ':memory:' and os.path.exists(db_path):
        try:
            os.remove(db_path)
        except OSError:
            pass
