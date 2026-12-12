import secrets
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from jwt.exceptions import PyJWTError

from api.helpers import create_audit_log, hash_password
from api.models import User
from api.services.lead_limits import ensure_user_limit

_GOOGLE_ISSUERS = ('accounts.google.com', 'https://accounts.google.com')
_GOOGLE_REQUEST = google_requests.Request()


class GoogleAuthConfigError(Exception):
    """Raised when Google authentication is not configured on the server."""


class GoogleAuthTransportError(Exception):
    """Raised when Google's verification service cannot be reached."""


class GoogleTokenValidationError(Exception):
    """Raised when a Google ID token fails signature, claims, or email verification."""


class GoogleAccountConflictError(Exception):
    """Raised when an email is already bound to a different Google subject."""


class GoogleAccountInactiveError(Exception):
    """Raised when a matched user account is inactive."""


def verify_google_id_token(credential: str, client_id: str | None = None) -> dict:
    """
    Verify a Google Identity Services ID token and return normalized profile claims.

    Validates token signature, issuer, expiration, audience, and email_verified=True.
    """
    expected_audience = (client_id if client_id is not None else getattr(settings, 'GOOGLE_CLIENT_ID', '')).strip()
    if not expected_audience:
        raise GoogleAuthConfigError('Google authentication is not configured.')

    if not isinstance(credential, str) or not credential.strip():
        raise GoogleTokenValidationError('Google credential token is required.')

    try:
        idinfo = id_token.verify_oauth2_token(
            credential.strip(),
            _GOOGLE_REQUEST,
            expected_audience,
        )
    except TransportError as exc:
        raise GoogleAuthTransportError('Unable to verify Google token at the moment.') from exc
    except (GoogleAuthError, PyJWTError, ValueError) as exc:
        raise GoogleTokenValidationError('Invalid or expired Google token.') from exc

    if idinfo.get('iss') not in _GOOGLE_ISSUERS:
        raise GoogleTokenValidationError('Invalid Google token issuer.')

    if idinfo.get('aud') != expected_audience:
        raise GoogleTokenValidationError('Invalid Google token audience.')

    if idinfo.get('email_verified') is not True:
        raise GoogleTokenValidationError('Google email address is not verified.')

    google_sub = (idinfo.get('sub') or '').strip()
    email = (idinfo.get('email') or '').strip().lower()
    if not google_sub or not email:
        raise GoogleTokenValidationError('Google token is missing required identity claims.')

    raw_name = (idinfo.get('name') or '').strip()
    name = (raw_name or email.split('@')[0] or 'BizHynt User')[:255]

    return {
        'sub': google_sub,
        'email': email,
        'name': name,
    }


def _validate_existing_user(user: User, google_sub: str) -> tuple[User, bool]:
    if not user.is_active:
        raise GoogleAccountInactiveError('Your account is inactive. Please contact an administrator.')

    if user.google_sub and user.google_sub != google_sub:
        raise GoogleAccountConflictError('This email is already linked to a different Google account.')

    if not user.google_sub:
        user.google_sub = google_sub
        user.save(update_fields=['google_sub', 'updated_at'])
        create_audit_log(
            actor_id=user.id,
            entity_type='user',
            entity_id=user.id,
            action='user_google_linked',
            new_value={'email': user.email},
        )

    return user, False


def authenticate_or_register_google_user(claims: dict) -> tuple[User, bool]:
    """
    Find an existing user by Google sub or verified email, or register a new lead_user.

    Preserves existing roles and credentials on account linking and handles concurrent
    registration safely via database transactions and unique constraints.
    """
    google_sub = claims['sub']
    email = claims['email']
    name = claims['name']

    with transaction.atomic():
        user = User.objects.select_for_update().filter(google_sub=google_sub).first()
        if user:
            return _validate_existing_user(user, google_sub)

        user = User.objects.select_for_update().filter(email=email).first()
        if user:
            return _validate_existing_user(user, google_sub)

        # Generate an unexposed random bcrypt credential to satisfy the NOT NULL password column.
        unusable_password_hash = hash_password(secrets.token_urlsafe(48))
        try:
            with transaction.atomic():
                user = User.objects.create(
                    name=name,
                    email=email,
                    google_sub=google_sub,
                    password=unusable_password_hash,
                    role='lead_user',
                    company_name='TechSolutions',
                    company_description='',
                    is_active=True,
                    created_by=None,
                )
        except IntegrityError:
            existing = User.objects.select_for_update().filter(
                Q(google_sub=google_sub) | Q(email=email)
            ).first()
            if not existing:
                raise
            return _validate_existing_user(existing, google_sub)

    create_audit_log(
        actor_id=user.id,
        entity_type='user',
        entity_id=user.id,
        action='user_registered_google',
        new_value={'role': user.role, 'email': user.email},
    )
    ensure_user_limit(user)
    return user, True
