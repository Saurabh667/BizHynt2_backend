import os
from pathlib import Path
from datetime import timedelta
import dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env file
dotenv.load_dotenv(BASE_DIR / '.env')

# SECRET_KEY = os.getenv('SECRET_KEY', 'django-insecure-secret-key')
SECRET_KEY = os.getenv('SECRET_KEY')
if not SECRET_KEY:
    raise ValueError("SECRET_KEY environment variable is not set")
DEBUG = os.getenv('DEBUG', 'True').lower() in ('true', '1', 't')

allowed_hosts_str = os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1')

ALLOWED_HOSTS = [
    host.strip()
    for host in allowed_hosts_str.split(',')
    if host.strip()
]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party apps
    'corsheaders',
    'rest_framework',

    # Local apps
    'api',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'api.middleware.ChunkedBodyContentLengthMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# Database - Existing MySQL database
# DATABASES = {
#     'default': {
#         'ENGINE': 'django.db.backends.mysql',
#         'NAME': os.getenv('DB_NAME', 'rts_lead_tracker'),
#         'USER': os.getenv('DB_USER', 'root'),
#         'PASSWORD': os.getenv('DB_PASSWORD', 'Yadav@1977'),
#         'HOST': os.getenv('DB_HOST', '127.0.0.1'),
#         'PORT': os.getenv('DB_PORT', '3306'),
#         'OPTIONS': {
#             'charset': 'utf8mb4',
#             'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
#         },
#     }
# }

DATABASES = {
    'default': {
        'ENGINE': 'api.db_backend',
        'NAME': os.getenv('DB_NAME'),
        'USER': os.getenv('DB_USER'),
        'PASSWORD': os.getenv('DB_PASSWORD'),
        'HOST': os.getenv('DB_HOST'),
        'PORT': os.getenv('DB_PORT', '4000'),
        # CONN_MAX_AGE is 0 so Django cleanly returns each connection to the
        # ASGI-safe LIFO pool in api.db_backend at request_finished (instead of
        # tying persistence to per-request ThreadSensitiveContext).
        'CONN_MAX_AGE': 0,
        'CONN_HEALTH_CHECKS': True,
        'OPTIONS': {
            'charset': 'utf8mb4',
            'connect_timeout': 10,
            'read_timeout': 30,
            'write_timeout': 30,
            'ssl': {
                'ca': str(BASE_DIR / (os.getenv('DB_SSL_CA') or 'certificates/ca.pem')),
            },
        },
    }
}

AUTH_PASSWORD_VALIDATORS = []

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True
APPEND_SLASH = False

STATIC_URL = 'static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# CORS Settings
_default_cors_origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://bizhynt.vercel.app",
]
_env_client_urls = [
    u.strip().rstrip('/')
    for u in os.getenv('CLIENT_URL', '').split(',')
    if u.strip()
]
CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOWED_ORIGINS = list(dict.fromkeys(_default_cors_origins + _env_client_urls))

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'bizhynt-default-cache',
    }
}

LEAD_DISCOVER_THROTTLE_RATE = os.getenv('LEAD_DISCOVER_THROTTLE_RATE', '60/min')
LEAD_SAVE_THROTTLE_RATE = os.getenv('LEAD_SAVE_THROTTLE_RATE', '30/min')

# REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'api.authentication.NestCompatibleJWTAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.AllowAny',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'lead_discover': LEAD_DISCOVER_THROTTLE_RATE,
        'lead_save': LEAD_SAVE_THROTTLE_RATE,
    },
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.FormParser',
        'rest_framework.parsers.MultiPartParser',
    ],
    'EXCEPTION_HANDLER': 'api.exceptions.custom_exception_handler',
}

# Application Custom Secrets
# JWT_SECRET = os.getenv('JWT_SECRET')
JWT_SECRET = os.getenv('JWT_SECRET')
if not JWT_SECRET:
    raise ValueError("JWT_SECRET is not configured")

JWT_EXPIRES_DAYS = int(os.getenv('JWT_EXPIRES_DAYS', '7'))
BCRYPT_ROUNDS = int(os.getenv('BCRYPT_ROUNDS', '12'))
# LEAD_IMPORT_SECURITY_KEY = os.getenv('LEAD_IMPORT_SECURITY_KEY')

LEAD_IMPORT_SECURITY_KEY = os.getenv('LEAD_IMPORT_SECURITY_KEY')
if not LEAD_IMPORT_SECURITY_KEY:
    raise ValueError("LEAD_IMPORT_SECURITY_KEY is not configured")

# AWS S3 Settings
AWS_REGION = os.getenv('AWS_REGION', 'ap-south-1')
AWS_S3_BUCKET_NAME = os.getenv('AWS_S3_BUCKET_NAME', 'asc-computer-services-1109')
AWS_ACCESS_KEY_ID = os.getenv('AWS_ACCESS_KEY_ID', '')
AWS_SECRET_ACCESS_KEY = os.getenv('AWS_SECRET_ACCESS_KEY', '')

# Super Admin Env Credentials
SUPER_ADMIN_NAME = os.getenv('SUPER_ADMIN_NAME', 'Saurabh Yadav')
SUPER_ADMIN_EMAIL = os.getenv('SUPER_ADMIN_EMAIL', 'saurabh@gmail.com')
# SUPER_ADMIN_PASSWORD = os.getenv('SUPER_ADMIN_PASSWORD')
SUPER_ADMIN_PASSWORD = os.getenv('SUPER_ADMIN_PASSWORD')

# Google OAuth / Identity Services
GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID', '').strip()

# Google Maps Platform Places API (New)
GOOGLE_MAPS_API_KEY = os.getenv('GOOGLE_MAPS_API_KEY', '').strip()
ENABLE_ASYNC_ENRICHMENT_THREADS = True

if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True



LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
        },
    },
    'loggers': {
        'django.request': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
    },
}