import logging
import re
from decimal import Decimal
import requests
from django.conf import settings

from api.models import GoogleApiUsageLog

logger = logging.getLogger(__name__)

TEXT_SEARCH_URL = 'https://places.googleapis.com/v1/places:searchText'
NEARBY_SEARCH_URL = 'https://places.googleapis.com/v1/places:searchNearby'
PLACE_DETAILS_URL = 'https://places.googleapis.com/v1/places/{place_id}'

# Strict field masks omitting `reviews`, `photos`, `rating`, and `userRatingCount`
# on search preview calls to minimize cost and payload size before saving.
SEARCH_PLACE_FIELDS = [
    'places.id',
    'places.displayName',
    'places.addressComponents',
    'places.types',
    'places.primaryTypeDisplayName',
    'places.googleMapsUri',
    'places.nationalPhoneNumber',
    'places.websiteUri',
]

TEXT_SEARCH_FIELD_MASK = ','.join(SEARCH_PLACE_FIELDS + ['nextPageToken'])
NEARBY_SEARCH_FIELD_MASK = ','.join(SEARCH_PLACE_FIELDS)

DETAILS_BASE_FIELDS = [
    'id',
    'displayName',
    'formattedAddress',
    'addressComponents',
    'location',
    'types',
    'primaryTypeDisplayName',
    'googleMapsUri',
    'businessStatus',
    'nationalPhoneNumber',
    'internationalPhoneNumber',
    'websiteUri',
    'rating',
    'userRatingCount',
]
DETAILS_FIELD_MASK_ENTERPRISE = ','.join(DETAILS_BASE_FIELDS)
DETAILS_FIELD_MASK_ATMOSPHERE = ','.join(DETAILS_BASE_FIELDS + ['reviews'])

# Estimated list rates per single request (USD) based on published Places API (New) SKUs
# before Google's monthly free-tier credits or volume tier discounts.
ESTIMATED_COST_PER_REQUEST = {
    ('text_search', 'essentials'): Decimal('0.000000'),
    ('text_search', 'pro'): Decimal('0.032000'),
    ('text_search', 'enterprise'): Decimal('0.035000'),
    ('text_search', 'enterprise_atmosphere'): Decimal('0.040000'),
    ('nearby_search', 'essentials'): Decimal('0.000000'),
    ('nearby_search', 'pro'): Decimal('0.032000'),
    ('nearby_search', 'enterprise'): Decimal('0.035000'),
    ('nearby_search', 'enterprise_atmosphere'): Decimal('0.040000'),
    ('place_details', 'essentials'): Decimal('0.005000'),
    ('place_details', 'pro'): Decimal('0.017000'),
    ('place_details', 'enterprise'): Decimal('0.020000'),
    ('place_details', 'enterprise_atmosphere'): Decimal('0.025000'),
}

ATMOSPHERE_FIELDS = {
    'reviews', 'editorialSummary', 'goodForChildren', 'allowsDogs', 'curbsidePickup',
    'delivery', 'dineIn', 'liveMusic', 'menuForChildren', 'outdoorSeating', 'reservable',
    'restroom', 'servesBeer', 'servesBreakfast', 'servesBrunch', 'servesDinner',
    'servesLunch', 'servesVegetarianFood', 'servesWine', 'takeout', 'parkingOptions',
    'paymentOptions', 'accessibilityOptions',
}
ENTERPRISE_FIELDS = {
    'rating', 'userRatingCount', 'websiteUri', 'nationalPhoneNumber',
    'internationalPhoneNumber', 'regularOpeningHours', 'currentOpeningHours',
    'priceLevel', 'priceRange',
}
PRO_FIELDS = {
    'displayName', 'formattedAddress', 'addressComponents', 'location', 'types',
    'primaryType', 'primaryTypeDisplayName', 'googleMapsUri', 'businessStatus',
    'plusCode', 'viewport', 'photos',
}


def infer_sku_tier_from_field_mask(field_mask: str) -> str:
    """
    Determine the highest applicable Google Places API (New) billing SKU tier
    triggered by the fields requested in `X-Goog-FieldMask`.
    """
    highest = 'essentials'
    for raw_token in str(field_mask or '').split(','):
        token = raw_token.strip()
        if not token or token == 'nextPageToken':
            continue
        field = token[7:] if token.startswith('places.') else token
        root_field = field.split('.', 1)[0]
        if root_field in ATMOSPHERE_FIELDS or field == '*':
            return 'enterprise_atmosphere'
        if root_field in ENTERPRISE_FIELDS:
            highest = 'enterprise'
        elif root_field in PRO_FIELDS and highest == 'essentials':
            highest = 'pro'
    return highest


class GooglePlacesError(Exception):
    """Base exception for Google Places API errors."""


class GooglePlacesConfigError(GooglePlacesError):
    """Raised when GOOGLE_MAPS_API_KEY is not configured."""


class GooglePlacesValidationError(GooglePlacesError):
    """Raised when search parameters fail validation."""


class GooglePlacesQuotaError(GooglePlacesError):
    """Raised when Google Places API quota or rate limit is exceeded."""


class GooglePlacesTransportError(GooglePlacesError):
    """Raised when Google Places API cannot be reached or returns an upstream failure."""


def _get_api_key() -> str:
    key = getattr(settings, 'GOOGLE_MAPS_API_KEY', '') or ''
    key = str(key).strip()
    if not key:
        raise GooglePlacesConfigError(
            'Google Maps Places API is not configured on the server.'
        )
    return key


def _log_usage(
    user,
    endpoint_type: str,
    sku_tier: str,
    field_mask: str,
    http_status: int,
    success: bool,
    results_count: int = 0,
    place_id: str | None = None,
    query_summary: str | None = None,
    error_message: str | None = None,
):
    resolved_tier = infer_sku_tier_from_field_mask(field_mask) if field_mask else sku_tier
    cost = ESTIMATED_COST_PER_REQUEST.get((endpoint_type, resolved_tier), Decimal('0.000000'))
    if not success:
        cost = Decimal('0.000000')
    try:
        GoogleApiUsageLog.objects.create(
            user=user if getattr(user, 'id', None) else None,
            endpoint_type=endpoint_type,
            sku_tier=resolved_tier,
            field_mask=field_mask,
            place_id=place_id,
            query_summary=(query_summary or '')[:500] or None,
            results_count=max(0, int(results_count or 0)),
            http_status=int(http_status or 0),
            success=bool(success),
            error_message=(error_message or '')[:500] or None,
            estimated_cost_usd=cost,
        )
    except Exception as exc:
        logger.warning('Failed to log Google API usage: %s', exc)


def _extract_address_parts(address_components) -> dict:
    city = None
    state = None
    country = None
    pincode = None

    if not isinstance(address_components, list):
        return {'city': None, 'state': None, 'country': None, 'pincode': None}

    for comp in address_components:
        types = comp.get('types') or []
        long_text = (comp.get('longText') or comp.get('shortText') or '').strip()
        if not long_text:
            continue
        if not city and ('locality' in types or 'postal_town' in types):
            city = long_text
        elif not city and 'administrative_area_level_2' in types:
            city = long_text
        if not state and 'administrative_area_level_1' in types:
            state = long_text
        if not country and 'country' in types:
            country = long_text
        if not pincode and 'postal_code' in types:
            pincode = long_text

    return {
        'city': city,
        'state': state,
        'country': country,
        'pincode': pincode,
    }


def _format_category(place: dict) -> str | None:
    primary = place.get('primaryTypeDisplayName')
    if isinstance(primary, dict) and primary.get('text'):
        return str(primary['text']).strip()
    types = place.get('types') or []
    for t in types:
        if t not in ('point_of_interest', 'establishment'):
            return str(t).replace('_', ' ').title()
    return None


def normalize_place(place: dict) -> dict:
    """Normalize a Places API (New) Place resource into BizHynt discovery format."""
    place_id = place.get('id')
    if not place_id and isinstance(place.get('name'), str) and place['name'].startswith('places/'):
        place_id = place['name'].split('/', 1)[1]

    display_name = place.get('displayName')
    name = (
        display_name.get('text')
        if isinstance(display_name, dict)
        else (display_name or None)
    )
    parts = _extract_address_parts(place.get('addressComponents'))
    location = place.get('location') or {}
    lat = location.get('latitude')
    lng = location.get('longitude')

    maps_url = place.get('googleMapsUri') or (
        f'https://www.google.com/maps/place/?q=place_id:{place_id}' if place_id else None
    )

    reviews_raw = place.get('reviews') or []
    reviews = []
    for r in reviews_raw[:5]:
        text_obj = r.get('text') or r.get('originalText') or {}
        author_obj = r.get('authorAttribution') or {}
        reviews.append({
            'author': author_obj.get('displayName'),
            'rating': r.get('rating'),
            'text': text_obj.get('text') if isinstance(text_obj, dict) else None,
            'relativeTime': r.get('relativePublishTimeDescription'),
        })

    return {
        'placeId': place_id,
        'name': name,
        'formattedAddress': place.get('formattedAddress') or None,
        'city': parts['city'],
        'state': parts['state'],
        'country': parts['country'],
        'pincode': parts['pincode'],
        'phone': place.get('nationalPhoneNumber') or place.get('internationalPhoneNumber') or None,
        'internationalPhone': place.get('internationalPhoneNumber') or None,
        'email': None,  # Google Places API does not provide email addresses.
        'website': place.get('websiteUri') or None,
        'category': _format_category(place),
        'types': place.get('types') or [],
        'googleMapsUrl': maps_url,
        'googleRating': place.get('rating'),
        'googleReviewCount': place.get('userRatingCount'),
        'businessStatus': place.get('businessStatus') or None,
        'location': {'latitude': lat, 'longitude': lng} if lat is not None and lng is not None else None,
        'reviews': reviews if reviews else None,
        'attribution': 'Powered by Google',
    }


def _execute_places_request(
    *,
    method: str,
    url: str,
    api_key: str,
    field_mask: str,
    user,
    endpoint_type: str,
    sku_tier: str,
    json_body: dict | None = None,
    place_id: str | None = None,
    query_summary: str | None = None,
) -> dict:
    headers = {
        'Content-Type': 'application/json',
        'X-Goog-Api-Key': api_key,
        'X-Goog-FieldMask': field_mask,
    }
    try:
        resp = requests.request(
            method=method,
            url=url,
            headers=headers,
            json=json_body,
            timeout=12,
        )
    except requests.RequestException as exc:
        _log_usage(
            user=user,
            endpoint_type=endpoint_type,
            sku_tier=sku_tier,
            field_mask=field_mask,
            http_status=503,
            success=False,
            place_id=place_id,
            query_summary=query_summary,
            error_message='Transport error reaching Google Places API',
        )
        raise GooglePlacesTransportError('Unable to reach Google Places API.') from exc

    if resp.status_code == 429:
        _log_usage(
            user=user,
            endpoint_type=endpoint_type,
            sku_tier=sku_tier,
            field_mask=field_mask,
            http_status=429,
            success=False,
            place_id=place_id,
            query_summary=query_summary,
            error_message='Google Places API rate limit or quota exceeded (429)',
        )
        raise GooglePlacesQuotaError(
            'Google Places API rate limit or quota reached. Please try again shortly.'
        )

    if resp.status_code >= 400:
        err_msg = 'Google Places API request failed.'
        try:
            err_data = resp.json()
            err_detail = (err_data.get('error') or {}).get('message')
            if err_detail:
                err_msg = str(err_detail)
        except Exception:
            pass
        _log_usage(
            user=user,
            endpoint_type=endpoint_type,
            sku_tier=sku_tier,
            field_mask=field_mask,
            http_status=resp.status_code,
            success=False,
            place_id=place_id,
            query_summary=query_summary,
            error_message=err_msg,
        )
        if resp.status_code == 400:
            raise GooglePlacesValidationError(err_msg)
        if resp.status_code in (401, 403):
            raise GooglePlacesConfigError(
                'Google Maps API key was rejected or lacks Places API (New) permissions.'
            )
        raise GooglePlacesTransportError(err_msg)

    try:
        payload = resp.json()
    except ValueError as exc:
        _log_usage(
            user=user,
            endpoint_type=endpoint_type,
            sku_tier=sku_tier,
            field_mask=field_mask,
            http_status=resp.status_code,
            success=False,
            place_id=place_id,
            query_summary=query_summary,
            error_message='Invalid JSON response from Google Places API',
        )
        raise GooglePlacesTransportError('Invalid response received from Google Places API.') from exc

    places_count = len(payload.get('places') or []) if 'places' in payload else (1 if payload.get('id') else 0)
    _log_usage(
        user=user,
        endpoint_type=endpoint_type,
        sku_tier=sku_tier,
        field_mask=field_mask,
        http_status=resp.status_code,
        success=True,
        results_count=places_count,
        place_id=place_id,
        query_summary=query_summary,
    )
    return payload


def search_text_places(
    user,
    text_query: str,
    page_token: str | None = None,
    page_size: int = 10,
    included_type: str | None = None,
) -> dict:
    """Execute Google Places Text Search (New) with a cost-controlled Enterprise field mask."""
    clean_query = str(text_query or '').strip()
    if not clean_query:
        raise GooglePlacesValidationError('Please enter a business name, category, or location to search.')

    api_key = _get_api_key()
    clamped_size = max(1, min(int(page_size or 10), 20))
    body: dict = {
        'textQuery': clean_query,
        'pageSize': clamped_size,
    }
    if page_token:
        body['pageToken'] = str(page_token).strip()
    if included_type:
        body['includedType'] = str(included_type).strip()

    payload = _execute_places_request(
        method='POST',
        url=TEXT_SEARCH_URL,
        api_key=api_key,
        field_mask=TEXT_SEARCH_FIELD_MASK,
        user=user,
        endpoint_type='text_search',
        sku_tier='enterprise',
        json_body=body,
        query_summary=clean_query,
    )

    places = [normalize_place(p) for p in (payload.get('places') or [])]
    return {
        'results': places,
        'nextPageToken': payload.get('nextPageToken') or None,
        'searchMode': 'text_search',
        'attribution': 'Powered by Google',
    }


def search_nearby_places(
    user,
    latitude: float,
    longitude: float,
    radius_meters: float = 5000.0,
    included_types: list[str] | None = None,
    max_result_count: int = 10,
) -> dict:
    """Execute Google Places Nearby Search (New) around a geographic coordinate."""
    try:
        lat = float(latitude)
        lng = float(longitude)
        radius = float(radius_meters)
    except (TypeError, ValueError) as exc:
        raise GooglePlacesValidationError('Valid numeric latitude, longitude, and radius are required.') from exc

    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        raise GooglePlacesValidationError('Latitude must be between -90 and 90, longitude between -180 and 180.')
    radius = max(100.0, min(radius, 50000.0))
    clamped_count = max(1, min(int(max_result_count or 10), 20))

    api_key = _get_api_key()
    body: dict = {
        'locationRestriction': {
            'circle': {
                'center': {'latitude': lat, 'longitude': lng},
                'radius': radius,
            }
        },
        'maxResultCount': clamped_count,
    }
    clean_types = [str(t).strip() for t in (included_types or []) if str(t).strip()]
    if clean_types:
        body['includedTypes'] = clean_types[:50]

    payload = _execute_places_request(
        method='POST',
        url=NEARBY_SEARCH_URL,
        api_key=api_key,
        field_mask=NEARBY_SEARCH_FIELD_MASK,
        user=user,
        endpoint_type='nearby_search',
        sku_tier='enterprise',
        json_body=body,
        query_summary=f'nearby:{lat:.4f},{lng:.4f} r={int(radius)}m',
    )

    places = [normalize_place(p) for p in (payload.get('places') or [])]
    return {
        'results': places,
        'nextPageToken': None,
        'searchMode': 'nearby_search',
        'attribution': 'Powered by Google',
    }


PLACE_ID_REGEX = re.compile(r'^[A-Za-z0-9_\-]{6,255}$')


def _validate_place_id(place_id: str) -> str:
    clean_id = str(place_id or '').strip()
    if not clean_id or not PLACE_ID_REGEX.fullmatch(clean_id):
        raise GooglePlacesValidationError('Invalid Google Place ID format.')
    return clean_id


def get_place_details(user, place_id: str, include_reviews: bool = False) -> dict:
    """
    Fetch fresh Place Details (New) by Place ID.

    Uses Enterprise field mask by default; only requests reviews (Enterprise + Atmosphere)
    when explicitly requested by the user.
    """
    clean_id = _validate_place_id(place_id)

    api_key = _get_api_key()
    field_mask = DETAILS_FIELD_MASK_ATMOSPHERE if include_reviews else DETAILS_FIELD_MASK_ENTERPRISE
    sku_tier = 'enterprise_atmosphere' if include_reviews else 'enterprise'

    payload = _execute_places_request(
        method='GET',
        url=PLACE_DETAILS_URL.format(place_id=clean_id),
        api_key=api_key,
        field_mask=field_mask,
        user=user,
        endpoint_type='place_details',
        sku_tier=sku_tier,
        place_id=clean_id,
        query_summary=f'details:{clean_id}',
    )
    return normalize_place(payload)
