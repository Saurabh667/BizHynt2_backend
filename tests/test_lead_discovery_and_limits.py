import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection
from rest_framework.test import APIClient

from api.authentication import generate_token
from api.helpers import hash_password
from api.models import (
    DomainType,
    GoogleApiUsageLog,
    Lead,
    LeadLimitSettings,
    User,
    UserLeadLimit,
    WeeklyLeadUsage,
)
from api.services.lead_limits import IST, get_week_bounds_ist


def _make_user(role='lead_user', name='Test User'):
    email = f'{role}_{uuid.uuid4().hex[:8]}@example.com'
    user = User.objects.create(
        name=name,
        email=email,
        password=hash_password('Password@123'),
        role=role,
        is_active=True,
    )
    return user, generate_token(user.id)


def _auth_client(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
    return client


class _MockHttpResponse:
    def __init__(self, status_code=200, json_data=None, text='', url='https://acme.example.com'):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = text
        self.url = url

    def json(self):
        return self._json


def _sample_google_places_response(place_id='ChIJ_TEST_001', name='Acme Dental Studio'):
    return {
        'places': [
            {
                'id': place_id,
                'displayName': {'text': name},
                'formattedAddress': '123 MG Road, Mumbai, Maharashtra 400001, India',
                'addressComponents': [
                    {'longText': 'Mumbai', 'types': ['locality']},
                    {'longText': 'Maharashtra', 'types': ['administrative_area_level_1']},
                    {'longText': 'India', 'types': ['country']},
                    {'longText': '400001', 'types': ['postal_code']},
                ],
                'location': {'latitude': 19.076, 'longitude': 72.8777},
                'types': ['dentist', 'health'],
                'primaryTypeDisplayName': {'text': 'Dentist'},
                'googleMapsUri': f'https://maps.google.com/?cid={place_id}',
                'businessStatus': 'OPERATIONAL',
                'nationalPhoneNumber': '022 2345 6789',
                'internationalPhoneNumber': '+91 22 2345 6789',
                'websiteUri': 'https://acme-dental.example.org',
                'rating': 4.7,
                'userRatingCount': 142,
            }
        ],
        'nextPageToken': 'NEXT_PAGE_TOKEN_123',
    }


@pytest.mark.django_db(transaction=True)
def test_discover_text_and_nearby_search_no_credit_consumed():
    user, token = _make_user('lead_user', 'Searcher A')
    client = _auth_client(token)

    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, _sample_google_places_response()),
    ) as mock_req:
        # Text Search
        res = client.get('/api/leads/discover/?businessName=Acme&city=Mumbai')
        assert res.status_code == 200
        data = res.json()
        assert data['success'] is True
        assert data['searchMode'] == 'text_search'
        assert data['nextPageToken'] == 'NEXT_PAGE_TOKEN_123'
        assert data['attribution'] == 'Powered by Google'
        assert len(data['results']) == 1
        place = data['results'][0]
        assert place['placeId'] == 'ChIJ_TEST_001'
        assert place['name'] == 'Acme Dental Studio'
        assert place['city'] == 'Mumbai'
        assert place['state'] == 'Maharashtra'
        assert place['hasPhone'] is True
        assert place['hasWebsite'] is True
        assert place['phoneAvailable'] == 'Yes'
        assert place['websiteAvailable'] == 'Yes'
        assert place['isSaved'] is False
        # Restricted fields MUST NOT be exposed before saving
        for hidden_key in (
            'phone', 'internationalPhone', 'website', 'formattedAddress',
            'googleRating', 'googleReviewCount', 'reviews', 'email',
            'leadScore', 'websiteStatus', 'socialMediaLinks',
        ):
            assert hidden_key not in place

        # Verify field mask excludes reviews/photos/rating/userRatingCount on search preview
        sent_headers = mock_req.call_args.kwargs['headers']
        assert 'reviews' not in sent_headers['X-Goog-FieldMask']
        assert 'photos' not in sent_headers['X-Goog-FieldMask']
        assert 'places.rating' not in sent_headers['X-Goog-FieldMask']
        assert 'places.userRatingCount' not in sent_headers['X-Goog-FieldMask']

        # Nearby Search
        res_nearby = client.get('/api/leads/discover/?mode=nearby&lat=19.076&lng=72.8777&radius=3000')
        assert res_nearby.status_code == 200
        assert res_nearby.json()['searchMode'] == 'nearby_search'

        # Direct details API request for unsaved Place ID is strictly blocked (403) with 0 Google calls
        calls_before_det = mock_req.call_count
        res_det_blocked = client.get('/api/leads/discover/details/ChIJ_TEST_001/')
        assert res_det_blocked.status_code == 403
        assert res_det_blocked.json()['code'] == 'LEAD_NOT_SAVED'
        assert mock_req.call_count == calls_before_det

    # Weekly usage remains 0 used / 15 remaining
    usage_res = client.get('/api/leads/weekly-usage/')
    assert usage_res.status_code == 200
    u_data = usage_res.json()
    assert u_data['weekly_limit'] == 15
    assert u_data['used'] == 0
    assert u_data['remaining'] == 15
    assert '+05:30' in u_data['reset_at']

    # Google API usage logged (2 search calls only; blocked detail made 0 external calls)
    assert GoogleApiUsageLog.objects.filter(user=user, success=True).count() == 2


@pytest.mark.django_db(transaction=True)
def test_discover_handles_api_errors_without_consuming_credits():
    user, token = _make_user('lead_user', 'Error User')
    client = _auth_client(token)

    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(429, {'error': {'message': 'Quota exceeded'}}),
    ):
        res = client.get('/api/leads/discover/?query=restaurants')
        assert res.status_code == 429
        assert res.json()['success'] is False

    usage = client.get('/api/leads/weekly-usage/').json()
    assert usage['used'] == 0
    assert usage['remaining'] == 15
    assert GoogleApiUsageLog.objects.filter(user=user, success=False, http_status=429).exists()


@pytest.mark.django_db(transaction=True)
def test_save_lead_enrichment_my_leads_integration_and_compliance():
    user, token = _make_user('lead_user', 'Saver User')
    client = _auth_client(token)

    sample_html = """
    <html>
      <head><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
      <body>
        <a href="mailto:hello@acmedental.example.org">Email Us</a>
        <a href="tel:+912223456789">Call Us</a>
        <a href="https://instagram.com/acmedental">IG</a>
        <a href="https://linkedin.com/company/acmedental">LI</a>
      </body>
    </html>
    """
    with patch(
        'api.services.lead_enrichment.requests.get',
        return_value=_MockHttpResponse(200, text=sample_html, url='https://acmedental.example.org'),
    ):
        res = client.post(
            '/api/leads/save/',
            {
                'placeId': 'ChIJ_SAVE_101',
                'name': 'Acme Dental Clinic',
                'phone': '022 9999 8888',
                'website': 'https://acmedental.example.org',
                'address': '123 MG Road, Mumbai',
                'city': 'Mumbai',
                'state': 'Maharashtra',
                'category': 'Dentist',
                'googleRating': 4.8,
                'googleReviewCount': 210,
            },
            format='json',
        )

    assert res.status_code == 201, res.json()
    body = res.json()
    assert body['success'] is True
    assert body['lead_id']
    assert body['weekly_usage']['used'] == 1
    assert body['weekly_usage']['remaining'] == 14

    saved_lead = Lead.objects.get(id=body['lead_id'])
    assert saved_lead.assigned_to_id == user.id
    assert saved_lead.created_by_id == user.id
    assert saved_lead.google_place_id == 'ChIJ_SAVE_101'
    assert saved_lead.source == 'Google Places'
    assert saved_lead.creation_method == 'google_places'
    # First-party website enrichment populated
    assert saved_lead.website_status == 'Active'
    assert saved_lead.https == 'Yes'
    assert saved_lead.mobile_responsive == 'Yes'
    assert saved_lead.email == 'hello@acmedental.example.org'
    assert saved_lead.email_source == 'Business Website'
    assert saved_lead.instagram == 'https://instagram.com/acmedental'
    assert saved_lead.linkedin == 'https://linkedin.com/company/acmedental'
    assert saved_lead.lead_score is not None
    # Google ToS compliance: restricted Google rating/reviews/photos are NOT permanently stored in DB
    assert saved_lead.google_rating is None
    assert saved_lead.google_review_count is None
    assert saved_lead.top_comments is None
    assert saved_lead.image_urls is None

    # Appears immediately in My Leads
    my_leads_res = client.get('/api/leads?scope=my')
    assert my_leads_res.status_code == 200
    ids = [l['id'] for l in my_leads_res.json()['leads']]
    assert saved_lead.id in ids

    # Works with existing CRM pipeline: status update, notes, follow-ups, analytics
    assert client.patch(f'/api/leads/{saved_lead.id}/status', {'status': 'contacted'}, format='json').status_code == 200
    assert client.post(f'/api/leads/{saved_lead.id}/notes', {'text': 'Called clinic'}, format='json').status_code == 200
    assert client.post(
        f'/api/leads/{saved_lead.id}/follow-ups',
        {'dueDate': '2026-12-20T10:00:00Z', 'note': 'Send proposal'},
        format='json',
    ).status_code == 200
    assert client.get('/api/leads/stats').json()['stats']['total'] >= 1

    # Hydrates live Google details when viewing lead detail
    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, _sample_google_places_response('ChIJ_SAVE_101', 'Acme Dental Clinic')['places'][0]),
    ):
        det_res = client.get(f'/api/leads/{saved_lead.id}')
        assert det_res.status_code == 200
        assert det_res.json()['lead']['liveGoogleData']['googleRating'] == 4.7


@pytest.mark.django_db(transaction=True)
def test_duplicate_prevention_and_per_user_data_isolation():
    user_a, token_a = _make_user('lead_user', 'User A')
    user_b, token_b = _make_user('lead_user', 'User B')
    client_a = _auth_client(token_a)
    client_b = _auth_client(token_b)

    payload = {
        'placeId': 'ChIJ_SHARED_999',
        'name': 'Shared Biz',
        'city': 'Pune',
        'enrichWebsite': False,
    }
    res1 = client_a.post('/api/leads/save/', payload, format='json')
    assert res1.status_code == 201
    lead_a_id = res1.json()['lead_id']

    # Saving duplicate for User A returns 409 and consumes NO extra credit
    res_dup = client_a.post('/api/leads/save/', payload, format='json')
    assert res_dup.status_code == 409
    assert res_dup.json()['message'] == 'This lead is already in your CRM.'
    assert res_dup.json()['weekly_usage']['used'] == 1

    # User B CAN save the same Place ID into User B's own CRM
    res_b = client_b.post('/api/leads/save/', payload, format='json')
    assert res_b.status_code == 201
    lead_b_id = res_b.json()['lead_id']
    assert lead_b_id != lead_a_id

    # Strict isolation: User B cannot view, modify, add notes/follow-ups, or delete User A's lead
    assert client_b.get(f'/api/leads/{lead_a_id}').status_code == 404
    assert client_b.put(f'/api/leads/{lead_a_id}', {'name': 'Hacked'}, format='json').status_code == 404
    assert client_b.patch(f'/api/leads/{lead_a_id}/status', {'status': 'contacted'}, format='json').status_code == 403
    assert client_b.post(f'/api/leads/{lead_a_id}/notes', {'text': 'Snooping'}, format='json').status_code == 404
    assert client_b.delete(f'/api/leads/{lead_a_id}').status_code == 403

    # User B's My Leads only contains User B's lead
    b_ids = {l['id'] for l in client_b.get('/api/leads?scope=my').json()['leads']}
    assert lead_b_id in b_ids
    assert lead_a_id not in b_ids


@pytest.mark.django_db(transaction=True)
def test_weekly_limit_exhaustion_failed_save_and_monday_ist_reset():
    user, token = _make_user('lead_user', 'Limit User')
    client = _auth_client(token)

    # Validation failure (missing name) must NOT consume credit
    bad_res = client.post('/api/leads/save/', {'placeId': 'ChIJ_BAD'}, format='json')
    assert bad_res.status_code == 400
    assert client.get('/api/leads/weekly-usage/').json()['used'] == 0

    # Save 15 leads (default weekly limit)
    for i in range(15):
        r = client.post(
            '/api/leads/save/',
            {'placeId': f'ChIJ_LIM_{i}', 'name': f'Biz {i}', 'enrichWebsite': False},
            format='json',
        )
        assert r.status_code == 201

    # 16th save must be blocked
    exhausted = client.post(
        '/api/leads/save/',
        {'placeId': 'ChIJ_LIM_15', 'name': 'Biz 15', 'enrichWebsite': False},
        format='json',
    )
    assert exhausted.status_code == 429
    assert exhausted.json()['message'] == 'Weekly lead limit reached.'
    assert exhausted.json()['weekly_usage']['remaining'] == 0

    # Verify IST Monday 12:00 AM reset math:
    # Sunday Dec 13, 2026 23:59:59 IST vs Monday Dec 14, 2026 00:00:00 IST
    sunday_night_ist = datetime(2026, 12, 13, 23, 59, 59, tzinfo=IST)
    monday_midnight_ist = datetime(2026, 12, 14, 0, 0, 0, tzinfo=IST)
    wk_sun, _, reset_sun = get_week_bounds_ist(sunday_night_ist)
    wk_mon, _, reset_mon = get_week_bounds_ist(monday_midnight_ist)
    assert wk_sun.isoformat() == '2026-12-07'
    assert reset_sun.isoformat() == '2026-12-14T00:00:00+05:30'
    assert wk_mon.isoformat() == '2026-12-14'
    assert reset_mon.isoformat() == '2026-12-21T00:00:00+05:30'

    # Simulate next week cycle: saving in the new week has 0 used / full 15 allowance
    with patch('api.views.discovery_views.get_week_bounds_ist', return_value=(wk_mon, monday_midnight_ist, reset_mon)):
        r_next = client.post(
            '/api/leads/save/',
            {'placeId': 'ChIJ_NEXT_WEEK_1', 'name': 'Next Week Biz', 'enrichWebsite': False},
            format='json',
        )
        assert r_next.status_code == 201
        assert r_next.json()['weekly_usage']['used'] == 1
        assert r_next.json()['weekly_usage']['remaining'] == 14


@pytest.mark.django_db(transaction=True)
def test_concurrent_saves_cannot_exceed_weekly_limit():
    if connection.vendor == 'sqlite':
        # Enable WAL / busy timeout on SQLite so concurrent test threads serialize cleanly
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA busy_timeout = 10000;')

    user, token = _make_user('lead_user', 'Concurrent User')
    UserLeadLimit.objects.update_or_create(user=user, defaults={'weekly_limit': 3})

    def attempt_save(idx):
        close_old_connections()
        c = _auth_client(token)
        try:
            res = c.post(
                '/api/leads/save/',
                {'placeId': f'ChIJ_CONC_{idx}', 'name': f'Conc Biz {idx}', 'enrichWebsite': False},
                format='json',
            )
            return res.status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(attempt_save, range(6)))

    assert statuses.count(201) == 3
    assert statuses.count(429) == 3

    week_start, _, _ = get_week_bounds_ist()
    usage = WeeklyLeadUsage.objects.get(user=user, week_start_date=week_start)
    assert usage.used_count == 3
    assert Lead.objects.filter(assigned_to=user).count() == 3


@pytest.mark.django_db(transaction=True)
def test_super_admin_lead_limit_management_and_rbac():
    super_admin, sa_token = _make_user('super_admin', 'Root Super Admin')
    normal_admin, admin_token = _make_user('admin', 'Regular Admin')
    user_a, user_a_token = _make_user('lead_user', 'Alpha User')

    sa_client = _auth_client(sa_token)
    admin_client = _auth_client(admin_token)
    user_client = _auth_client(user_a_token)

    # Normal users and non-super admins MUST NOT access super admin limit endpoints
    for forbidden_client in (user_client, admin_client):
        assert forbidden_client.get('/api/admin/lead-limits/').status_code == 403
        assert forbidden_client.get(f'/api/admin/lead-limits/{user_a.id}/').status_code == 403
        assert forbidden_client.patch(
            f'/api/admin/lead-limits/{user_a.id}/', {'weeklyLimit': 999}, format='json'
        ).status_code == 403
        assert forbidden_client.patch(
            '/api/admin/lead-limits/default/', {'defaultWeeklyLimit': 999}, format='json'
        ).status_code == 403
        assert forbidden_client.get('/api/admin/lead-usage/').status_code == 403

    # User A saves 2 leads under default limit 15
    for i in range(2):
        assert user_client.post(
            '/api/leads/save/',
            {'placeId': f'ChIJ_SA_{i}', 'name': f'SA Biz {i}', 'enrichWebsite': False},
            format='json',
        ).status_code == 201

    # Super Admin lists limits
    list_res = sa_client.get('/api/admin/lead-limits/?search=Alpha')
    assert list_res.status_code == 200
    found = [u for u in list_res.json()['users'] if u['userId'] == user_a.id]
    assert len(found) == 1
    assert found[0]['weeklyLimit'] == 15
    assert found[0]['used'] == 2
    assert found[0]['remaining'] == 13

    # Super Admin updates User A's limit to 30 -> existing usage (2) MUST be preserved!
    upd_res = sa_client.patch(
        f'/api/admin/lead-limits/{user_a.id}/', {'weeklyLimit': 30}, format='json'
    )
    assert upd_res.status_code == 200
    assert upd_res.json()['weeklyLimit'] == 30
    assert upd_res.json()['used'] == 2
    assert upd_res.json()['remaining'] == 28

    # Super Admin changes global default limit from 15 -> 25
    # Existing users without explicit rows keep 15, User A keeps 30, NEW user gets 25!
    def_res = sa_client.patch(
        '/api/admin/lead-limits/default/', {'defaultWeeklyLimit': 25}, format='json'
    )
    assert def_res.status_code == 200
    assert def_res.json()['defaultWeeklyLimit'] == 25

    assert UserLeadLimit.objects.get(user=user_a).weekly_limit == 30
    assert UserLeadLimit.objects.get(user=normal_admin).weekly_limit == 15

    # Register a new user via API -> receives current default (25)
    new_email = f'fresh_{uuid.uuid4().hex[:8]}@example.com'
    reg_res = sa_client.post(
        '/api/auth/register',
        {
            'name': 'Fresh User',
            'email': new_email,
            'password': 'Password@123',
            'userType': 'lead_user',
        },
        format='json',
    )
    assert reg_res.status_code == 201
    fresh_user = User.objects.get(email=new_email)
    assert UserLeadLimit.objects.get(user=fresh_user).weekly_limit == 25

    # Super Admin monitors usage stats & Google API usage
    stats_res = sa_client.get('/api/admin/lead-usage/')
    assert stats_res.status_code == 200
    s_data = stats_res.json()
    assert s_data['totalLeadsSavedThisWeek'] >= 2
    assert s_data['defaultWeeklyLimit'] == 25
    assert 'googleApiUsage' in s_data

    # Reset global default back to 15
    LeadLimitSettings.objects.filter(id=1).update(default_weekly_limit=15)


@pytest.mark.django_db(transaction=True)
def test_empty_search_and_delete_lead_do_not_change_credits_and_queries_are_bounded(django_assert_num_queries):
    super_admin, sa_token = _make_user('super_admin', 'SA Query Checker')
    user, u_token = _make_user('lead_user', 'Delete Test User')
    u_client = _auth_client(u_token)
    sa_client = _auth_client(sa_token)

    # Empty search returns 0 results and consumes 0 credits
    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, {'places': []}),
    ):
        r_empty = u_client.get('/api/leads/discover/?query=nonexistentxyz123')
        assert r_empty.status_code == 200
        assert r_empty.json()['count'] == 0
    assert u_client.get('/api/leads/weekly-usage/').json()['used'] == 0

    # Save 1 lead -> 1 credit used
    r_save = u_client.post(
        '/api/leads/save/',
        {'placeId': 'ChIJ_DEL_1', 'name': 'Delete Check Biz', 'enrichWebsite': False},
        format='json',
    )
    assert r_save.status_code == 201
    lead_id = r_save.json()['lead_id']
    assert u_client.get('/api/leads/weekly-usage/').json()['used'] == 1

    # Super Admin deletes the lead -> weekly credit count remains 1 (neither refunded nor double-charged)
    assert sa_client.delete(f'/api/leads/{lead_id}').status_code == 200
    assert u_client.get('/api/leads/weekly-usage/').json()['used'] == 1

    # Verify Admin lead-limits list uses bounded constant queries (no N+1)
    for idx in range(5):
        _make_user('lead_user', f'Paginated User {idx}')

    with django_assert_num_queries(6):
        res_limits = sa_client.get('/api/admin/lead-limits/?pageSize=25')
        assert res_limits.status_code == 200


@pytest.mark.django_db(transaction=True)
def test_db_transaction_failure_consumes_zero_credits_and_limit_decrease_preserves_usage():
    super_admin, sa_token = _make_user('super_admin', 'SA Decrease')
    user, u_token = _make_user('lead_user', 'Txn Failure User')
    sa_client = _auth_client(sa_token)
    u_client = _auth_client(u_token)

    # TEST 9: Simulated DB failure during Lead.objects.create rolls back credit deduction
    with patch('api.views.discovery_views.Lead.objects.create', side_effect=RuntimeError('Simulated DB write failure')):
        with pytest.raises(RuntimeError):
            u_client.post(
                '/api/leads/save/',
                {'placeId': 'ChIJ_TXN_FAIL', 'name': 'Rollback Biz', 'enrichWebsite': False},
                format='json',
            )
    assert u_client.get('/api/leads/weekly-usage/').json()['used'] == 0

    # Save 3 leads -> 3 used, 12 remaining
    for i in range(3):
        assert u_client.post(
            '/api/leads/save/',
            {'placeId': f'ChIJ_DEC_{i}', 'name': f'Dec Biz {i}', 'enrichWebsite': False},
            format='json',
        ).status_code == 201

    # Super Admin decreases limit from 15 -> 2 -> used remains 3, remaining is 0
    dec_res = sa_client.patch(
        f'/api/admin/lead-limits/{user.id}/', {'weeklyLimit': 2}, format='json'
    )
    assert dec_res.status_code == 200
    assert dec_res.json()['weeklyLimit'] == 2
    assert dec_res.json()['used'] == 3
    assert dec_res.json()['remaining'] == 0

    # Further save blocked cleanly
    blocked = u_client.post(
        '/api/leads/save/',
        {'placeId': 'ChIJ_DEC_BLOCKED', 'name': 'Blocked Biz', 'enrichWebsite': False},
        format='json',
    )
    assert blocked.status_code == 429


@pytest.mark.django_db(transaction=True)
def test_security_place_id_injection_and_eligible_assignees_isolation():
    user_a, token_a = _make_user('lead_user', 'Owner A')
    user_b, token_b = _make_user('lead_user', 'Attacker B')
    client_a = _auth_client(token_a)
    client_b = _auth_client(token_b)

    res_save = client_a.post(
        '/api/leads/save/',
        {'placeId': 'ChIJ_SEC_001', 'name': 'Private Biz', 'enrichWebsite': False},
        format='json',
    )
    assert res_save.status_code == 201
    lead_id = res_save.json()['lead_id']

    # Cross-user eligible-assignees lookup blocked
    assert client_b.get(f'/api/leads/{lead_id}/eligible-assignees').status_code == 404

    # Invalid / injection Place IDs rejected with 400
    assert client_a.get('/api/leads/discover/details/bad..place?x=1').status_code == 400
    assert client_a.post(
        '/api/leads/save/',
        {'placeId': 'A' * 300, 'name': 'Oversized Place', 'enrichWebsite': False},
        format='json',
    ).status_code == 400


@pytest.mark.django_db(transaction=True)
def test_drf_user_specific_throttling_for_discover_and_save():
    from django.core.cache import cache
    from django.test import override_settings

    cache.clear()
    user_a, token_a = _make_user('lead_user', 'Throttle A')
    user_b, token_b = _make_user('lead_user', 'Throttle B')
    client_a = _auth_client(token_a)
    client_b = _auth_client(token_b)

    with override_settings(
        REST_FRAMEWORK={
            'DEFAULT_AUTHENTICATION_CLASSES': ['api.authentication.NestCompatibleJWTAuthentication'],
            'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.AllowAny'],
            'DEFAULT_THROTTLE_RATES': {'lead_discover': '2/min', 'lead_save': '2/min'},
            'EXCEPTION_HANDLER': 'api.exceptions.custom_exception_handler',
        }
    ):
        with patch(
            'api.services.google_places.requests.request',
            return_value=_MockHttpResponse(200, _sample_google_places_response()),
        ):
            assert client_a.get('/api/leads/discover/?query=coffee').status_code == 200
            assert client_a.get('/api/leads/discover/?query=coffee').status_code == 200
            throttled_disc = client_a.get('/api/leads/discover/?query=coffee')
            assert throttled_disc.status_code == 429
            # User B is NOT throttled when User A hits limit
            assert client_b.get('/api/leads/discover/?query=coffee').status_code == 200

        # Save throttle is also user-specific and does not consume weekly allowance when throttled
        assert client_a.post(
            '/api/leads/save/',
            {'placeId': 'ChIJ_THR_1', 'name': 'Thr 1', 'enrichWebsite': False},
            format='json',
        ).status_code == 201
        assert client_a.post(
            '/api/leads/save/',
            {'placeId': 'ChIJ_THR_2', 'name': 'Thr 2', 'enrichWebsite': False},
            format='json',
        ).status_code == 201
        throttled_save = client_a.post(
            '/api/leads/save/',
            {'placeId': 'ChIJ_THR_3', 'name': 'Thr 3', 'enrichWebsite': False},
            format='json',
        )
        assert throttled_save.status_code == 429
        assert client_b.post(
            '/api/leads/save/',
            {'placeId': 'ChIJ_THR_3', 'name': 'Thr 3', 'enrichWebsite': False},
            format='json',
        ).status_code == 201
    cache.clear()


@pytest.mark.django_db(transaction=True)
def test_async_save_on_demand_enrichment_dedup_and_retry():
    user, token = _make_user('lead_user', 'Async Enrich User')
    client = _auth_client(token)

    # Async save returns immediately without executing external website HTTP request
    with patch('api.services.lead_enrichment.requests.get') as mock_get:
        res_save = client.post(
            '/api/leads/save/',
            {
                'placeId': 'ChIJ_ASYNC_1',
                'name': 'Async Biz',
                'website': 'https://async-biz.example.org',
                'enrichMode': 'async',
            },
            format='json',
        )
        assert res_save.status_code == 201
        mock_get.assert_not_called()
        lead_id = res_save.json()['lead_id']
        assert res_save.json()['lead']['enrichmentStatus'] == 'pending'

    # First enrichment fails (network unreachable) -> recorded as failed with error message
    import requests as req_lib
    with patch('api.services.lead_enrichment.requests.get', side_effect=req_lib.Timeout('timed out')):
        r_fail = client.post(f'/api/leads/{lead_id}/enrich/', {}, format='json')
        assert r_fail.status_code == 200
        assert r_fail.json()['enriched'] is False
        assert r_fail.json()['lead']['enrichmentStatus'] == 'failed'
        assert 'Timeout' in (r_fail.json()['lead']['enrichmentError'] or '')

    # Retry succeeds -> completed
    html_ok = '<html><head><meta name="viewport" content="width=device-width"></head><body><a href="mailto:team@async-biz.example.org">Mail</a></body></html>'
    with patch(
        'api.services.lead_enrichment.requests.get',
        return_value=_MockHttpResponse(200, text=html_ok, url='https://async-biz.example.org'),
    ) as mock_get_ok:
        r_ok = client.post(f'/api/leads/{lead_id}/enrich/', {}, format='json')
        assert r_ok.status_code == 200
        assert r_ok.json()['enriched'] is True
        assert r_ok.json()['lead']['enrichmentStatus'] == 'completed'
        assert r_ok.json()['lead']['email'] == 'team@async-biz.example.org'
        assert mock_get_ok.call_count >= 1

        # Duplicate enrich call without force=true avoids outbound HTTP call
        mock_get_ok.reset_mock()
        r_dup = client.post(f'/api/leads/{lead_id}/enrich/', {}, format='json')
        assert r_dup.status_code == 200
        assert r_dup.json()['alreadyEnriched'] is True
        mock_get_ok.assert_not_called()

    # In-progress enrichment returns 409 Conflict
    Lead.objects.filter(id=lead_id).update(enrichment_status='processing')
    r_busy = client.post(f'/api/leads/{lead_id}/enrich/', {}, format='json')
    assert r_busy.status_code == 409


@pytest.mark.django_db(transaction=True)
def test_google_api_sku_cost_inference_and_error_logging():
    from decimal import Decimal
    from api.services.google_places import infer_sku_tier_from_field_mask

    assert infer_sku_tier_from_field_mask('id') == 'essentials'
    assert infer_sku_tier_from_field_mask('places.id,places.displayName,places.formattedAddress') == 'pro'
    assert infer_sku_tier_from_field_mask('places.id,places.displayName,places.rating') == 'enterprise'
    assert infer_sku_tier_from_field_mask('id,displayName,rating,reviews') == 'enterprise_atmosphere'

    sa, sa_token = _make_user('super_admin', 'Cost SA')
    u, u_token = _make_user('lead_user', 'Cost User')
    sa_client = _auth_client(sa_token)
    u_client = _auth_client(u_token)

    # Save ChIJ_COST_1 so user owns it and can query /details/
    assert u_client.post(
        '/api/leads/save/',
        {'placeId': 'ChIJ_COST_1', 'name': 'Cost Biz', 'enrichWebsite': False},
        format='json',
    ).status_code == 201

    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, _sample_google_places_response()['places'][0]),
    ):
        # Default Place Details -> enterprise ($0.020)
        assert u_client.get('/api/leads/discover/details/ChIJ_COST_1/').status_code == 200
        # Include reviews -> enterprise_atmosphere ($0.025)
        assert u_client.get('/api/leads/discover/details/ChIJ_COST_1/?includeReviews=true').status_code == 200

    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(400, {'error': {'message': 'Invalid query parameter'}}),
    ):
        assert u_client.get('/api/leads/discover/?query=bad').status_code == 400

    logs = list(GoogleApiUsageLog.objects.filter(user=u).order_by('id'))
    assert len(logs) == 3
    assert logs[0].sku_tier == 'enterprise'
    assert logs[0].estimated_cost_usd == Decimal('0.020000')
    assert logs[1].sku_tier == 'enterprise_atmosphere'
    assert logs[1].estimated_cost_usd == Decimal('0.025000')
    assert logs[2].success is False
    assert logs[2].estimated_cost_usd == Decimal('0.000000')
    assert logs[2].error_message == 'Invalid query parameter'

    usage_res = sa_client.get('/api/admin/lead-usage/').json()
    assert len(usage_res['googleApiUsage']['recentErrors']) >= 1
    assert usage_res['googleApiUsage']['recentErrors'][0]['errorMessage'] == 'Invalid query parameter'


@pytest.mark.django_db(transaction=True)
def test_two_level_visibility_unlock_on_save_and_cross_user_protection():
    user_a, token_a = _make_user('lead_user', 'Level User A')
    user_b, token_b = _make_user('lead_user', 'Level User B')
    client_a = _auth_client(token_a)
    client_b = _auth_client(token_b)

    place_payload = _sample_google_places_response('ChIJ_TWO_LVL', 'ABC Digital Agency')
    place_detail_raw = place_payload['places'][0]

    # 1. Discover returns Level-1 Preview ONLY (no phone, website, rating, review count, address)
    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, place_payload),
    ):
        disc = client_a.get('/api/leads/discover/?category=Marketing+Agency&city=Mumbai').json()
    preview = disc['results'][0]
    assert preview['name'] == 'ABC Digital Agency'
    assert preview['hasPhone'] is True
    assert preview['hasWebsite'] is True
    assert 'phone' not in preview
    assert 'website' not in preview
    assert 'googleRating' not in preview
    assert 'googleReviewCount' not in preview

    # 2. Unsaved Place ID cannot access full details
    assert client_a.get('/api/leads/discover/details/ChIJ_TWO_LVL/').status_code == 403

    # 3. User A saves via Place ID (fetchPlaceDetails=True) -> backend fetches Place Details, unlocks full info
    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, place_detail_raw),
    ) as mock_google, patch(
        'api.services.lead_enrichment.requests.get',
        return_value=_MockHttpResponse(200, text='<html><head><meta name="viewport" content="width=device-width"></head></html>', url='https://acme-dental.example.org'),
    ):
        save_res = client_a.post(
            '/api/leads/save/',
            {'placeId': 'ChIJ_TWO_LVL', 'fetchPlaceDetails': True, 'enrichMode': 'sync'},
            format='json',
        )
        assert save_res.status_code == 201
        saved = save_res.json()
        assert saved['weekly_usage']['used'] == 1
        assert saved['lead']['website'] == 'https://acme-dental.example.org'
        assert saved['lead']['liveGoogleData']['phone'] == '022 2345 6789'
        assert saved['lead']['liveGoogleData']['googleRating'] == 4.7
        assert saved['lead']['liveGoogleData']['googleReviewCount'] == 142
        assert saved['lead']['websiteStatus'] == 'Active'
        lead_a_id = saved['lead_id']

        # Duplicate save by User A makes ZERO Google API calls and consumes ZERO credits
        calls_before_dup = mock_google.call_count
        dup_res = client_a.post(
            '/api/leads/save/',
            {'placeId': 'ChIJ_TWO_LVL', 'fetchPlaceDetails': True},
            format='json',
        )
        assert dup_res.status_code == 409
        assert dup_res.json()['weekly_usage']['used'] == 1
        assert mock_google.call_count == calls_before_dup

    # 4. User A can now access unlocked /details/ and My Leads; User B CANNOT!
    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, place_detail_raw),
    ):
        det_a = client_a.get('/api/leads/discover/details/ChIJ_TWO_LVL/')
        assert det_a.status_code == 200
        assert det_a.json()['lead']['id'] == lead_a_id
        assert det_a.json()['place']['phone'] == '022 2345 6789'

    # User B has NOT saved ChIJ_TWO_LVL -> blocked (403 on /details/, 404 on /leads/<id>)
    assert client_b.get('/api/leads/discover/details/ChIJ_TWO_LVL/').status_code == 403
    assert client_b.get(f'/api/leads/{lead_a_id}').status_code == 404

    # User B Discover preview also still shows isSaved=False and hides phone/website
    with patch(
        'api.services.google_places.requests.request',
        return_value=_MockHttpResponse(200, place_payload),
    ):
        disc_b = client_b.get('/api/leads/discover/?category=Marketing+Agency&city=Mumbai').json()
        assert disc_b['results'][0]['isSaved'] is False
        assert 'phone' not in disc_b['results'][0]


@pytest.mark.django_db(transaction=True)
def test_super_admin_interactive_limit_controls_details_and_persistence():
    from datetime import date

    super_admin, sa_token = _make_user('super_admin', 'SA Controls')
    user_x, ux_token = _make_user('lead_user', 'Control User X')
    sa_client = _auth_client(sa_token)
    ux_client = _auth_client(ux_token)

    # Seed a prior week usage record and save 2 leads in current week
    WeeklyLeadUsage.objects.create(
        user=user_x,
        week_start_date=date(2026, 11, 30),
        used_count=4,
    )
    for i in range(2):
        assert ux_client.post(
            '/api/leads/save/',
            {'placeId': f'ChIJ_CTRL_{i}', 'name': f'Ctrl Biz {i}', 'enrichWebsite': False},
            format='json',
        ).status_code == 201

    # 1. Increase limit from 15 to 25 (e.g. +10) -> used=2, remaining=23
    r_inc = sa_client.patch(f'/api/admin/lead-limits/{user_x.id}/', {'weeklyLimit': 25}, format='json')
    assert r_inc.status_code == 200
    assert r_inc.json()['weeklyLimit'] == 25
    assert r_inc.json()['used'] == 2
    assert r_inc.json()['remaining'] == 23

    # 2. Decrease limit to 10 -> used=2, remaining=8
    r_dec = sa_client.patch(f'/api/admin/lead-limits/{user_x.id}/', {'weeklyLimit': 10}, format='json')
    assert r_dec.status_code == 200
    assert r_dec.json()['weeklyLimit'] == 10
    assert r_dec.json()['used'] == 2
    assert r_dec.json()['remaining'] == 8

    # Negative limit rejected
    assert sa_client.patch(f'/api/admin/lead-limits/{user_x.id}/', {'weeklyLimit': -5}, format='json').status_code == 400

    # 3 & 4. Set custom limit to 0 -> used remains 2, remaining=0, existing leads untouched, new save blocked
    r_zero = sa_client.patch(f'/api/admin/lead-limits/{user_x.id}/', {'weeklyLimit': 0}, format='json')
    assert r_zero.status_code == 200
    assert r_zero.json()['weeklyLimit'] == 0
    assert r_zero.json()['used'] == 2
    assert r_zero.json()['remaining'] == 0
    assert Lead.objects.filter(assigned_to=user_x).count() == 2
    assert ux_client.post(
        '/api/leads/save/',
        {'placeId': 'ChIJ_CTRL_BLOCK', 'name': 'Blocked', 'enrichWebsite': False},
        format='json',
    ).status_code == 429

    # 5. User Usage Details endpoint returns percentage, weekStart, resetAt, previousWeeks, recentSavedLeads
    det = sa_client.get(f'/api/admin/lead-limits/{user_x.id}/')
    assert det.status_code == 200
    d_json = det.json()
    assert d_json['weeklyLimit'] == 0
    assert d_json['used'] == 2
    assert d_json['remaining'] == 0
    assert d_json['usagePercentage'] == 100.0
    assert d_json['weekStart']
    assert '+05:30' in d_json['resetAt']
    assert len(d_json['previousWeeks']) == 1
    assert d_json['previousWeeks'][0]['used'] == 4
    assert len(d_json['recentSavedLeads']) == 2

    # 6. Persistence across fresh list read + lastActivityAt populated
    list_res = sa_client.get(f'/api/admin/lead-limits/?search={user_x.email}')
    assert list_res.status_code == 200
    row = list_res.json()['users'][0]
    assert row['weeklyLimit'] == 0
    assert row['used'] == 2
    assert row['remaining'] == 0
    assert row['lastActivityAt'] is not None





