import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.db import IntegrityError
from django.test import override_settings
from rest_framework.test import APIClient

from api.google_auth import verify_google_id_token
from api.helpers import hash_password, verify_password
from api.models import AuditLog, User


def _generate_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    pem_private = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public_key))
    jwk_dict['kid'] = 'test-google-kid-1'
    jwk_dict['use'] = 'sig'
    jwk_dict['alg'] = 'RS256'
    return pem_private, {'keys': [jwk_dict]}


def _sign_test_google_token(private_pem, payload_overrides=None):
    now = int(time.time())
    payload = {
        'iss': 'https://accounts.google.com',
        'aud': 'test-google-client-id.apps.googleusercontent.com',
        'sub': f'google-sub-{uuid.uuid4().hex}',
        'email': f'google_user_{uuid.uuid4().hex[:10]}@example.com',
        'email_verified': True,
        'name': 'Google Test User',
        'iat': now - 10,
        'exp': now + 3600,
    }
    if payload_overrides:
        payload.update(payload_overrides)
    return jwt.encode(
        payload,
        private_pem,
        algorithm='RS256',
        headers={'kid': 'test-google-kid-1'},
    )


class _MockCertResponse:
    def __init__(self, status_code, body_bytes):
        self.status = status_code
        self.data = body_bytes


class _MockGoogleRequest:
    def __init__(self, jwks_payload):
        self._body = json.dumps(jwks_payload).encode('utf-8')

    def __call__(self, url, method='GET', body=None, headers=None, timeout=None, **kwargs):
        return _MockCertResponse(200, self._body)


@pytest.fixture
def cleanup_test_users():
    created_emails = []
    created_subs = []

    def track(email=None, sub=None):
        if email:
            created_emails.append(email.lower())
        if sub:
            created_subs.append(sub)

    yield track

    users = list(User.objects.filter(email__in=created_emails))
    if created_subs:
        users.extend(list(User.objects.filter(google_sub__in=created_subs)))
    user_ids = list({u.id for u in users})
    if user_ids:
        AuditLog.objects.filter(entity_type='user', entity_id__in=user_ids).delete()
        AuditLog.objects.filter(actor_id__in=user_ids).delete()
        User.objects.filter(id__in=user_ids).delete()


@pytest.mark.django_db(transaction=True)
@override_settings(GOOGLE_CLIENT_ID='test-google-client-id.apps.googleusercontent.com')
def test_google_new_user_registration_login_and_no_duplicates(cleanup_test_users):
    private_pem, jwks = _generate_rsa_keypair()
    sub = f'sub_{uuid.uuid4().hex}'
    email = f'new_google_{uuid.uuid4().hex[:8]}@example.com'
    cleanup_test_users(email=email, sub=sub)

    token = _sign_test_google_token(
        private_pem,
        {'sub': sub, 'email': email, 'name': 'Alice Google'},
    )

    client = APIClient()
    with patch('api.google_auth._GOOGLE_REQUEST', _MockGoogleRequest(jwks)):
        # 1 & 2: New user registers and receives role=lead_user, is_active=True
        res = client.post(
            '/api/auth/google/',
            {
                'credential': token,
                # Attempt role/company escalation via payload (must be ignored)
                'role': 'super_admin',
                'userType': 'admin',
                'companyName': 'EvilCorp',
            },
            format='json',
        )
        assert res.status_code == 201
        data = res.json()
        assert data['success'] is True
        assert data['isNewUser'] is True
        assert data['token']
        assert data['user']['email'] == email
        assert data['user']['name'] == 'Alice Google'
        assert data['user']['role'] == 'lead_user'
        assert data['user']['isActive'] is True
        assert data['user']['companyName'] == 'TechSolutions'
        assert 'password' not in data['user']
        assert 'google_sub' not in data['user']

        db_user = User.objects.get(email=email)
        assert db_user.google_sub == sub
        assert db_user.role == 'lead_user'
        assert db_user.is_active is True
        assert db_user.password and db_user.password.startswith('$2')

        # 3 & 4: Same Google user logs in again without duplication
        res_again = client.post('/api/auth/google/', {'credential': token}, format='json')
        assert res_again.status_code == 200
        data_again = res_again.json()
        assert data_again['success'] is True
        assert data_again['isNewUser'] is False
        assert data_again['user']['id'] == db_user.id
        assert data_again['user']['role'] == 'lead_user'
        assert User.objects.filter(email=email).count() == 1
        assert User.objects.filter(google_sub=sub).count() == 1

        # Verify issued JWT works on protected routes and enforces lead_user RBAC
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {data_again['token']}")
        me_res = client.get('/api/auth/me')
        assert me_res.status_code == 200
        assert me_res.json()['user']['role'] == 'lead_user'

        leads_res = client.get('/api/leads')
        assert leads_res.status_code == 200
        dash_res = client.get('/api/leads/dashboard')
        assert dash_res.status_code == 200
        cust_res = client.get('/api/customers')
        assert cust_res.status_code == 200

        # Unauthorized for admin endpoints
        assert client.get('/api/admin/overview').status_code == 403
        assert client.get('/api/teams').status_code == 403
        assert client.get('/api/admin/audit-logs').status_code == 403
        assert client.post('/api/auth/register', {'name': 'X', 'email': 'x@example.com', 'password': 'Password123'}, format='json').status_code == 403


@pytest.mark.django_db(transaction=True)
@override_settings(GOOGLE_CLIENT_ID='test-google-client-id.apps.googleusercontent.com')
def test_google_rejects_invalid_expired_wrong_audience_and_unverified_tokens(cleanup_test_users):
    private_pem, jwks = _generate_rsa_keypair()
    client = APIClient()

    # Missing credential
    assert client.post('/api/auth/google/', {}, format='json').status_code == 400
    assert client.post('/api/auth/google/', {'credential': '   '}, format='json').status_code == 400

    with patch('api.google_auth._GOOGLE_REQUEST', _MockGoogleRequest(jwks)):
        # Forged / malformed token
        assert client.post('/api/auth/google/', {'credential': 'forged.jwt.token'}, format='json').status_code == 401

        # Structurally valid JWT signed by an attacker's RSA key (invalid signature)
        attacker_pem, _ = _generate_rsa_keypair()
        forged_sig_token = _sign_test_google_token(attacker_pem)
        assert client.post('/api/auth/google/', {'credential': forged_sig_token}, format='json').status_code == 401

        # Expired token
        expired_email = f'expired_{uuid.uuid4().hex[:8]}@example.com'
        cleanup_test_users(email=expired_email)
        expired_token = _sign_test_google_token(
            private_pem,
            {'email': expired_email, 'exp': int(time.time()) - 120, 'iat': int(time.time()) - 3720},
        )
        assert client.post('/api/auth/google/', {'credential': expired_token}, format='json').status_code == 401
        assert not User.objects.filter(email=expired_email).exists()

        # Wrong audience
        wrong_aud_email = f'wrongaud_{uuid.uuid4().hex[:8]}@example.com'
        cleanup_test_users(email=wrong_aud_email)
        wrong_aud_token = _sign_test_google_token(
            private_pem,
            {'email': wrong_aud_email, 'aud': 'other-app-client-id.apps.googleusercontent.com'},
        )
        assert client.post('/api/auth/google/', {'credential': wrong_aud_token}, format='json').status_code == 401
        assert not User.objects.filter(email=wrong_aud_email).exists()

        # Wrong issuer
        wrong_iss_token = _sign_test_google_token(
            private_pem,
            {'iss': 'https://evil.example.com'},
        )
        assert client.post('/api/auth/google/', {'credential': wrong_iss_token}, format='json').status_code == 401

        # Unverified email
        unverified_email = f'unverified_{uuid.uuid4().hex[:8]}@example.com'
        cleanup_test_users(email=unverified_email)
        unverified_token = _sign_test_google_token(
            private_pem,
            {'email': unverified_email, 'email_verified': False},
        )
        res_unverified = client.post('/api/auth/google/', {'credential': unverified_token}, format='json')
        assert res_unverified.status_code == 401
        assert not User.objects.filter(email=unverified_email).exists()


@pytest.mark.django_db(transaction=True)
@override_settings(GOOGLE_CLIENT_ID='test-google-client-id.apps.googleusercontent.com')
def test_google_account_linking_preserves_role_and_prevents_takeover(cleanup_test_users):
    private_pem, jwks = _generate_rsa_keypair()
    email = f'existing_admin_{uuid.uuid4().hex[:8]}@example.com'
    sub = f'sub_link_{uuid.uuid4().hex}'
    other_sub = f'sub_other_{uuid.uuid4().hex}'
    cleanup_test_users(email=email, sub=sub)

    existing_user = User.objects.create(
        name='Existing Admin',
        email=email,
        password=hash_password('StrongPass@123'),
        role='admin',
        company_name='Acme Corp',
        is_active=True,
    )

    client = APIClient()
    token = _sign_test_google_token(private_pem, {'sub': sub, 'email': email, 'name': 'Changed Name'})
    other_token = _sign_test_google_token(private_pem, {'sub': other_sub, 'email': email})

    with patch('api.google_auth._GOOGLE_REQUEST', _MockGoogleRequest(jwks)):
        # Link existing account by verified email without overwriting role/company/password
        res = client.post('/api/auth/google/', {'credential': token}, format='json')
        assert res.status_code == 200
        data = res.json()
        assert data['isNewUser'] is False
        assert data['user']['id'] == existing_user.id
        assert data['user']['role'] == 'admin'
        assert data['user']['companyName'] == 'Acme Corp'

        existing_user.refresh_from_db()
        assert existing_user.google_sub == sub
        assert existing_user.role == 'admin'
        assert verify_password('StrongPass@123', existing_user.password)

        # Password login still works after linking
        pw_res = client.post('/api/auth/login', {'email': email, 'password': 'StrongPass@123'}, format='json')
        assert pw_res.status_code == 200

        # Different Google sub claiming same email is rejected (conflict)
        conflict_res = client.post('/api/auth/google/', {'credential': other_token}, format='json')
        assert conflict_res.status_code == 409

        # Inactive account cannot sign in via Google
        existing_user.is_active = False
        existing_user.save(update_fields=['is_active'])
        inactive_res = client.post('/api/auth/google/', {'credential': token}, format='json')
        assert inactive_res.status_code == 403


@pytest.mark.django_db(transaction=True)
@override_settings(GOOGLE_CLIENT_ID='test-google-client-id.apps.googleusercontent.com')
def test_google_concurrent_registration_is_idempotent(cleanup_test_users):
    private_pem, jwks = _generate_rsa_keypair()
    sub = f'sub_conc_{uuid.uuid4().hex}'
    email = f'conc_{uuid.uuid4().hex[:8]}@example.com'
    cleanup_test_users(email=email, sub=sub)

    token = _sign_test_google_token(private_pem, {'sub': sub, 'email': email, 'name': 'Concurrent User'})

    def attempt():
        c = APIClient()
        return c.post('/api/auth/google/', {'credential': token}, format='json')

    with patch('api.google_auth._GOOGLE_REQUEST', _MockGoogleRequest(jwks)):
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: attempt(), range(2)))

    statuses = sorted(r.status_code for r in responses)
    assert all(code in (200, 201) for code in statuses)
    assert User.objects.filter(email=email).count() == 1
    assert User.objects.filter(google_sub=sub).count() == 1


@pytest.mark.django_db(transaction=True)
def test_super_admin_login_and_permissions_preserved():
    client = APIClient()
    res = client.post(
        '/api/auth/login',
        {
            'email': settings.SUPER_ADMIN_EMAIL,
            'password': settings.SUPER_ADMIN_PASSWORD,
        },
        format='json',
    )
    assert res.status_code == 200
    data = res.json()
    assert data['success'] is True
    assert data['token']
    assert data['user']['email'] == settings.SUPER_ADMIN_EMAIL.strip().lower()
    assert data['user']['role'] == 'super_admin'

    client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['token']}")
    assert client.get('/api/auth/me').status_code == 200
    assert client.get('/api/admin/overview').status_code == 200
    assert client.get('/api/teams').status_code == 200
    assert client.get('/api/leads').status_code == 200
    assert client.get('/api/leads/dashboard').status_code == 200
    assert client.get('/api/customers').status_code == 200
