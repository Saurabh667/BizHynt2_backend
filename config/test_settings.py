"""
Isolated SQLite test settings for running BizHynt automated tests offline
without mutating the remote TiDB Cloud database.
"""
import os

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-bizhynt-suite')
os.environ.setdefault('JWT_SECRET', 'test-jwt-secret-for-bizhynt-suite')
os.environ.setdefault('LEAD_IMPORT_SECURITY_KEY', 'test-import-security-key')

from config.settings import *  # noqa: F401, F403

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': os.path.join(BASE_DIR, 'test_db.sqlite3'),
        'OPTIONS': {
            'timeout': 30,
            'transaction_mode': 'IMMEDIATE',
        },
    }
}

GOOGLE_MAPS_API_KEY = os.getenv('GOOGLE_MAPS_API_KEY', 'test-google-places-api-key')
BCRYPT_ROUNDS = 4
ENABLE_ASYNC_ENRICHMENT_THREADS = False

REST_FRAMEWORK = {
    **REST_FRAMEWORK,  # noqa: F405
    'DEFAULT_THROTTLE_RATES': {
        'lead_discover': '1000/min',
        'lead_save': '1000/min',
    },
}
