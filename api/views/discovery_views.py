from contextlib import nullcontext
import re
import threading

from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from api.helpers import create_audit_log, get_lead_detail_queryset, present_lead
from api.import_util import clean_email, norm_phone, norm_website
from api.models import DomainType, Lead, LeadAssignmentHistory, UserLeadLimit, WeeklyLeadUsage
from api.permissions import IsAuthenticated
from api.throttling import UserScopedRateThrottle
from api.services.google_places import (
    GooglePlacesConfigError,
    GooglePlacesError,
    GooglePlacesQuotaError,
    GooglePlacesTransportError,
    GooglePlacesValidationError,
    get_place_details,
    search_nearby_places,
    search_text_places,
)
from api.services.lead_enrichment import (
    compute_lead_score,
    enrich_from_business_website,
    spawn_background_enrichment,
)
from api.services.lead_limits import (
    ensure_user_limit,
    ensure_weekly_usage,
    format_weekly_usage,
    get_user_weekly_usage_summary,
    get_week_bounds_ist,
)


_SQLITE_USER_LOCKS_GUARD = threading.Lock()
_SQLITE_USER_LOCKS = {}


def _get_user_save_lock(user_id: int):
    if connection.vendor != 'sqlite':
        return nullcontext()
    with _SQLITE_USER_LOCKS_GUARD:
        lock = _SQLITE_USER_LOCKS.get(user_id)
        if lock is None:
            lock = threading.Lock()
            _SQLITE_USER_LOCKS[user_id] = lock
        return lock


def present_discover_preview(place: dict, saved_lead_id: int | None = None) -> dict:
    """
    Serializer for Level-1 (Before Saving) Discover Leads preview.

    Strictly exposes only non-sensitive preview fields and boolean availability
    indicators (`hasPhone`, `hasWebsite`), never returning raw phone numbers,
    website URLs, ratings, review counts, addresses, emails, or enrichment data.
    """
    place_id = place.get('placeId')
    city = place.get('city')
    state = place.get('state')
    country = place.get('country')
    location_parts = [p for p in (city, state) if p]
    if not location_parts and country:
        location_parts = [country]

    has_phone = bool(place.get('phone') or place.get('internationalPhone'))
    has_website = bool(place.get('website'))

    return {
        'placeId': place_id,
        'name': place.get('name'),
        'category': place.get('category'),
        'city': city,
        'state': state,
        'country': country,
        'locationLabel': ', '.join(location_parts) if location_parts else None,
        'hasPhone': has_phone,
        'hasWebsite': has_website,
        'phoneAvailable': 'Yes' if has_phone else 'No',
        'websiteAvailable': 'Yes' if has_website else 'No',
        'googleMapsUrl': place.get('googleMapsUrl'),
        'isSaved': bool(saved_lead_id),
        'savedLeadId': saved_lead_id,
        'attribution': 'Powered by Google',
    }


def _find_user_duplicate_lead(user_id: int, *, place_id: str | None, email: str | None, phone: str, website: str, name: str):
    """Check whether this lead already exists in the authenticated user's own CRM."""
    user_leads = Lead.objects.filter(Q(assigned_to_id=user_id) | Q(created_by_id=user_id))

    if place_id:
        match = user_leads.filter(google_place_id=place_id).only('id', 'name', 'google_place_id').first()
        if match:
            return match

    if email:
        match = user_leads.filter(email__iexact=email).only('id', 'name', 'email').first()
        if match:
            return match

    if phone or website:
        q_pw = Q()
        if phone:
            q_pw |= Q(phone__isnull=False) & ~Q(phone='')
        if website:
            q_pw |= Q(website__isnull=False) & ~Q(website='')

        candidates = user_leads.filter(q_pw).values_list('id', 'name', 'phone', 'website')
        norm_name = (name or '').strip().lower()
        for cid, cname, cphone, cwebsite in candidates:
            if phone and norm_phone(cphone) == phone:
                return Lead(id=cid, name=cname)
            if website and norm_website(cwebsite) == website:
                if not norm_name or (cname or '').strip().lower() == norm_name:
                    return Lead(id=cid, name=cname)

    return None


def _resolve_domain_type(user, domain_type_id=None, category_hint: str | None = None) -> DomainType | None:
    if domain_type_id not in (None, '', 'all'):
        try:
            dt_id = int(domain_type_id)
        except (TypeError, ValueError):
            return None
        return DomainType.objects.filter(id=dt_id, is_active=True).first()

    if category_hint:
        matched = DomainType.objects.filter(is_active=True, name__iexact=category_hint.strip()).first()
        if matched:
            return matched

    first_active = DomainType.objects.filter(is_active=True).order_by('id').first()
    if first_active:
        return first_active

    general, _ = DomainType.objects.get_or_create(
        name='General',
        defaults={'description': 'Default category for discovered leads', 'is_active': True, 'created_by': user},
    )
    return general


def _build_text_query(params) -> str:
    parts = []
    for key in ('query', 'q', 'keyword', 'businessName', 'business_name', 'category', 'city', 'state', 'location'):
        val = (params.get(key) or '').strip()
        if val and val.lower() not in [p.lower() for p in parts]:
            parts.append(val)
    return ' '.join(parts).strip()


def _handle_places_exception(exc: Exception) -> Response:
    if isinstance(exc, GooglePlacesValidationError):
        return Response({'success': False, 'message': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    if isinstance(exc, GooglePlacesQuotaError):
        return Response({'success': False, 'message': str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
    if isinstance(exc, GooglePlacesConfigError):
        return Response({'success': False, 'message': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if isinstance(exc, GooglePlacesTransportError):
        return Response({'success': False, 'message': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({'success': False, 'message': 'Unexpected error during lead discovery.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class LeadDiscoverView(APIView):
    """Search businesses via Google Maps Platform Places API (New) without consuming credits."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [UserScopedRateThrottle]
    throttle_scope = 'lead_discover'

    def get(self, request):
        params = request.query_params
        mode = (params.get('mode') or '').strip().lower()
        lat = params.get('lat') or params.get('latitude')
        lng = params.get('lng') or params.get('longitude')
        page_size = params.get('pageSize') or params.get('limit') or 10

        try:
            page_size_int = max(1, min(int(page_size), 20))
        except (TypeError, ValueError):
            page_size_int = 10

        try:
            if mode == 'nearby' or (lat is not None and lng is not None and str(lat).strip() and str(lng).strip()):
                radius = params.get('radius') or 5000
                cat = (params.get('includedType') or params.get('category') or '').strip()
                included_types = [cat.lower().replace(' ', '_')] if cat else None
                data = search_nearby_places(
                    user=request.user,
                    latitude=lat,
                    longitude=lng,
                    radius_meters=radius,
                    included_types=included_types,
                    max_result_count=page_size_int,
                )
            else:
                text_query = _build_text_query(params)
                page_token = (params.get('pageToken') or params.get('page_token') or '').strip() or None
                included_type = (params.get('includedType') or '').strip() or None
                data = search_text_places(
                    user=request.user,
                    text_query=text_query,
                    page_token=page_token,
                    page_size=page_size_int,
                    included_type=included_type,
                )
        except Exception as exc:
            return _handle_places_exception(exc)

        results = data.get('results') or []
        place_ids = [r['placeId'] for r in results if r.get('placeId')]
        saved_map = {}
        if place_ids:
            saved_rows = (
                Lead.objects.filter(
                    Q(assigned_to_id=request.user.id) | Q(created_by_id=request.user.id),
                    google_place_id__in=place_ids,
                )
                .values('id', 'google_place_id')
            )
            saved_map = {row['google_place_id']: row['id'] for row in saved_rows}

        preview_results = [
            present_discover_preview(
                item,
                saved_lead_id=saved_map.get(item.get('placeId')) if item.get('placeId') else None,
            )
            for item in results
        ]

        usage = get_user_weekly_usage_summary(request.user)
        return Response({
            'success': True,
            'results': preview_results,
            'count': len(preview_results),
            'nextPageToken': data.get('nextPageToken'),
            'searchMode': data.get('searchMode'),
            'attribution': data.get('attribution', 'Powered by Google'),
            'weekly_usage': usage,
        })


class LeadDiscoverDetailsView(APIView):
    """
    Return Level-2 unlocked full details for a Place ID ONLY if the authenticated
    user already saved this business to their own CRM. Unsaved leads are blocked.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [UserScopedRateThrottle]
    throttle_scope = 'lead_discover'

    def get(self, request, place_id):
        import re as _re
        clean_pid = str(place_id or '').strip()
        if not clean_pid or not _re.fullmatch(r'[A-Za-z0-9_\-]{6,255}', clean_pid):
            return Response(
                {'success': False, 'message': 'Invalid Google Place ID format.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        saved_lead = (
            get_lead_detail_queryset()
            .filter(
                Q(assigned_to_id=request.user.id) | Q(created_by_id=request.user.id),
                google_place_id=clean_pid,
            )
            .first()
        )
        if not saved_lead:
            return Response(
                {
                    'success': False,
                    'code': 'LEAD_NOT_SAVED',
                    'message': 'Save this lead to your CRM to unlock full business details.',
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        presented_lead = present_lead(saved_lead)
        include_reviews = str(request.query_params.get('includeReviews', '')).lower() in ('true', '1', 'yes')
        refresh_google = str(request.query_params.get('refreshGoogle', 'true')).lower() != 'false'
        live_place = None
        if refresh_google:
            try:
                live_place = get_place_details(request.user, clean_pid, include_reviews=include_reviews)
            except GooglePlacesError:
                live_place = None

        if live_place:
            presented_lead['liveGoogleData'] = live_place

        return Response({
            'success': True,
            'lead': presented_lead,
            'place': live_place,
            'attribution': 'Powered by Google',
        })


class LeadWeeklyUsageView(APIView):
    """Return the authenticated user's weekly allowance, used credits, remaining credits, and IST reset timestamp."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        usage = get_user_weekly_usage_summary(request.user)
        return Response({
            'success': True,
            **usage,
        })


class LeadSaveDiscoveredView(APIView):
    """
    Atomically save a discovered business into the existing Lead model (My Leads)
    while enforcing per-user duplicate prevention and weekly credit limits.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [UserScopedRateThrottle]
    throttle_scope = 'lead_save'

    def post(self, request):
        user = request.user
        data = request.data if isinstance(request.data, dict) else {}

        place_id = str(data.get('placeId') or data.get('googlePlaceId') or data.get('google_place_id') or '').strip() or None
        if place_id and not re.fullmatch(r'[A-Za-z0-9_\-]{6,255}', place_id):
            return Response(
                {'success': False, 'message': 'Invalid Google Place ID format.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        week_start_date, _, next_reset_ist = get_week_bounds_ist()

        # Pre-flight duplicate & allowance check BEFORE making an outbound Google Place Details call
        if place_id:
            existing_by_place = (
                Lead.objects.filter(
                    Q(assigned_to_id=user.id) | Q(created_by_id=user.id),
                    google_place_id=place_id,
                )
                .only('id', 'name')
                .first()
            )
            if existing_by_place:
                pre_limit = ensure_user_limit(user)
                pre_used_row = WeeklyLeadUsage.objects.filter(
                    user_id=user.id, week_start_date=week_start_date
                ).only('used_count').first()
                pre_used = int(pre_used_row.used_count) if pre_used_row else 0
                return Response(
                    {
                        'success': False,
                        'already_exists': True,
                        'code': 'DUPLICATE_LEAD',
                        'message': 'This lead is already in your CRM.',
                        'lead_id': existing_by_place.id,
                        'weekly_usage': {
                            'limit': int(pre_limit.weekly_limit),
                            'used': pre_used,
                            'remaining': max(0, int(pre_limit.weekly_limit) - pre_used),
                        },
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            pre_limit = ensure_user_limit(user)
            pre_used_row = WeeklyLeadUsage.objects.filter(
                user_id=user.id, week_start_date=week_start_date
            ).only('used_count').first()
            pre_used = int(pre_used_row.used_count) if pre_used_row else 0
            if pre_used >= int(pre_limit.weekly_limit):
                return Response(
                    {
                        'success': False,
                        'code': 'WEEKLY_LIMIT_REACHED',
                        'message': 'Weekly lead limit reached.',
                        'weekly_usage': {
                            'limit': int(pre_limit.weekly_limit),
                            'used': pre_used,
                            'remaining': 0,
                        },
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )

        # Fetch full Place Details on save when requested by Discover preview (since preview
        # intentionally withholds phone, website, rating, reviews, and full address).
        live_google_data = None
        raw_name_input = str(data.get('name') or '').strip()
        should_fetch_details = bool(place_id and data.get('fetchPlaceDetails'))
        if should_fetch_details:
            try:
                live_google_data = get_place_details(user, place_id, include_reviews=False)
            except Exception as exc:
                if not raw_name_input:
                    return _handle_places_exception(exc)

        name = (
            raw_name_input
            or str((live_google_data or {}).get('name') or '').strip()
        )
        if not name:
            return Response(
                {'success': False, 'message': 'Business name is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(name) > 255:
            name = name[:255]

        raw_website = str(data.get('website') or (live_google_data or {}).get('website') or '').strip()[:500] or None
        raw_email = clean_email(data.get('email'))
        if raw_email and len(raw_email) > 255:
            return Response(
                {'success': False, 'message': 'Email exceeds 255 characters.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        raw_phone = str(data.get('phone') or (live_google_data or {}).get('phone') or '').strip()[:100] or None
        category = str(data.get('category') or data.get('primaryDomain') or (live_google_data or {}).get('category') or '').strip() or None
        final_domain = str(data.get('finalDomain') or '').strip() or None
        city = str(data.get('city') or (live_google_data or {}).get('city') or '').strip()[:100] or None
        state = str(data.get('state') or (live_google_data or {}).get('state') or '').strip()[:100] or None
        country = str(data.get('country') or (live_google_data or {}).get('country') or '').strip()[:100] or None
        pincode = str(data.get('pincode') or (live_google_data or {}).get('pincode') or '').strip()[:20] or None
        raw_address = str(data.get('address') or data.get('formattedAddress') or (live_google_data or {}).get('formattedAddress') or '').strip() or None
        rating_hint = data.get('googleRating') if data.get('googleRating') is not None else (live_google_data or {}).get('googleRating')
        review_count_hint = data.get('googleReviewCount') if data.get('googleReviewCount') is not None else (live_google_data or {}).get('googleReviewCount')

        domain = _resolve_domain_type(user, data.get('domainTypeId'), category_hint=category)
        if not domain:
            return Response(
                {'success': False, 'message': 'Selected domain type does not exist or is inactive.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Determine enrichment mode:
        # - 'async': saves immediately with enrichment_status='pending' and spawns background crawl
        # - 'sync' (default when enrichWebsite=True): fast 2.5s synchronous crawl for immediate fields
        # - 'none' (enrichWebsite=False): skips website crawl
        enrich_enabled = data.get('enrichWebsite', True)
        enrich_mode = str(data.get('enrichMode') or ('sync' if enrich_enabled else 'none')).strip().lower()
        should_spawn_async = False

        if enrich_mode == 'async' and raw_website:
            enriched = {
                'website_status': None,
                'https': None,
                'mobile_responsive': None,
                'page_speed': None,
                'outdated_indicators': None,
                'email': None,
                'email_count': None,
                'email_source': None,
                'email_type': None,
                'all_emails': None,
                'facebook': None,
                'instagram': None,
                'linkedin': None,
                'youtube': None,
                'social_media_found': None,
                'social_media_links': None,
                'website_phone': None,
                'lead_score': compute_lead_score(
                    phone=raw_phone,
                    google_rating=rating_hint,
                    google_review_count=review_count_hint,
                ),
                'enrichment_error': None,
            }
            enrichment_status = 'pending'
            enriched_at = None
            should_spawn_async = True
        elif enrich_mode == 'sync' and enrich_enabled and raw_website:
            enriched = enrich_from_business_website(
                raw_website,
                existing_phone=raw_phone,
                google_rating=rating_hint,
                google_review_count=review_count_hint,
                timeout_seconds=2.5,
            )
            enrichment_status = 'failed' if enriched.get('enrichment_error') else 'completed'
            enriched_at = timezone.now()
        else:
            enriched = enrich_from_business_website(
                None,
                existing_phone=raw_phone,
                google_rating=rating_hint,
                google_review_count=review_count_hint,
            )
            enrichment_status = 'skipped'
            enriched_at = None

        effective_email = raw_email or enriched.get('email')
        # For Google Places leads, prefer first-party website phone to avoid permanently
        # warehousing restricted Google Maps content; for non-Google saves keep raw_phone.
        effective_phone = enriched.get('website_phone') or (None if place_id else raw_phone)
        effective_address = None if place_id else raw_address
        maps_url = (
            f'https://www.google.com/maps/place/?q=place_id:{place_id}'
            if place_id
            else (str(data.get('googleMapsUrl') or '').strip() or None)
        )

        norm_p = norm_phone(effective_phone)
        norm_w = norm_website(raw_website)

        with _get_user_save_lock(user.id):
            ensure_user_limit(user)
            ensure_weekly_usage(user, week_start_date=week_start_date)

            with transaction.atomic():
                limit_obj = UserLeadLimit.objects.select_for_update().get(user_id=user.id)
                usage_obj = WeeklyLeadUsage.objects.select_for_update().get(
                    user_id=user.id, week_start_date=week_start_date
                )

                weekly_usage_payload = format_weekly_usage(
                    limit_obj.weekly_limit, usage_obj.used_count, next_reset_ist, week_start_date
                )

                # 1. Duplicate check in this user's own CRM (consumes NO credit)
                duplicate = _find_user_duplicate_lead(
                    user.id,
                    place_id=place_id,
                    email=effective_email,
                    phone=norm_p,
                    website=norm_w,
                    name=name,
                )
                if duplicate:
                    return Response(
                        {
                            'success': False,
                            'already_exists': True,
                            'code': 'DUPLICATE_LEAD',
                            'message': 'This lead is already in your CRM.',
                            'lead_id': duplicate.id,
                            'weekly_usage': {
                                'limit': weekly_usage_payload['limit'],
                                'used': weekly_usage_payload['used'],
                                'remaining': weekly_usage_payload['remaining'],
                            },
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                # 2. Enforce weekly credit limit atomically (row lock + conditional SQL update)
                if usage_obj.used_count >= limit_obj.weekly_limit:
                    return Response(
                        {
                            'success': False,
                            'code': 'WEEKLY_LIMIT_REACHED',
                            'message': 'Weekly lead limit reached.',
                            'weekly_usage': {
                                'limit': weekly_usage_payload['limit'],
                                'used': weekly_usage_payload['used'],
                                'remaining': 0,
                            },
                        },
                        status=status.HTTP_429_TOO_MANY_REQUESTS,
                    )

                updated_rows = WeeklyLeadUsage.objects.filter(
                    id=usage_obj.id, used_count__lt=limit_obj.weekly_limit
                ).update(used_count=F('used_count') + 1)
                if updated_rows == 0:
                    return Response(
                        {
                            'success': False,
                            'code': 'WEEKLY_LIMIT_REACHED',
                            'message': 'Weekly lead limit reached.',
                            'weekly_usage': {
                                'limit': weekly_usage_payload['limit'],
                                'used': limit_obj.weekly_limit,
                                'remaining': 0,
                            },
                        },
                        status=status.HTTP_429_TOO_MANY_REQUESTS,
                    )
                usage_obj.refresh_from_db(fields=['used_count'])

                # 3. Create Lead in the existing `leads` table assigned to this user
                lead = Lead.objects.create(
                    name=name,
                    email=effective_email,
                    phone=effective_phone,
                    company=name,
                    website=raw_website,
                    address=effective_address,
                    primary_domain=(category or domain.name)[:150],
                    final_domain=final_domain[:150] if final_domain else None,
                    country=country,
                    state=state,
                    city=city,
                    pincode=pincode,
                    website_status=enriched.get('website_status'),
                    https=enriched.get('https'),
                    mobile_responsive=enriched.get('mobile_responsive'),
                    page_speed=enriched.get('page_speed'),
                    outdated_indicators=enriched.get('outdated_indicators'),
                    lead_score=enriched.get('lead_score'),
                    # Google-restricted rating/reviews/photos are NOT warehoused permanently in DB
                    google_rating=None,
                    google_review_count=None,
                    google_reviews_url=None,
                    google_maps_url=maps_url,
                    facebook=enriched.get('facebook'),
                    instagram=enriched.get('instagram'),
                    linkedin=enriched.get('linkedin'),
                    youtube=enriched.get('youtube'),
                    social_media_found=enriched.get('social_media_found'),
                    social_media_links=enriched.get('social_media_links'),
                    email_count=enriched.get('email_count'),
                    email_source=enriched.get('email_source'),
                    email_type=enriched.get('email_type'),
                    all_emails=enriched.get('all_emails'),
                    source='Google Places',
                    status='new',
                    creation_method='google_places',
                    google_place_id=place_id,
                    enrichment_status=enrichment_status,
                    enrichment_error=enriched.get('enrichment_error'),
                    enriched_at=enriched_at,
                    created_by=user,
                    assigned_to=user,
                    domain_type=domain,
                )

                LeadAssignmentHistory.objects.create(
                    lead=lead,
                    to_user=user,
                    performed_by=user,
                    action='assigned',
                )

                create_audit_log(
                    actor_id=user.id,
                    entity_type='lead',
                    entity_id=lead.id,
                    action='lead_saved_from_discovery',
                    new_value={
                        'googlePlaceId': place_id,
                        'domainTypeId': domain.id,
                        'usedCount': usage_obj.used_count,
                    },
                )

                updated_usage = format_weekly_usage(
                    limit_obj.weekly_limit, usage_obj.used_count, next_reset_ist, week_start_date
                )

        if should_spawn_async:
            spawn_background_enrichment(lead.id)

        lead = get_lead_detail_queryset().get(id=lead.id)
        presented_lead = present_lead(lead)
        if live_google_data:
            presented_lead['liveGoogleData'] = live_google_data
        return Response(
            {
                'success': True,
                'message': 'Lead saved successfully.',
                'lead_id': lead.id,
                'lead': presented_lead,
                'weekly_usage': {
                    'limit': updated_usage['limit'],
                    'used': updated_usage['used'],
                    'remaining': updated_usage['remaining'],
                    'reset_at': updated_usage['reset_at'],
                },
            },
            status=status.HTTP_201_CREATED,
        )
