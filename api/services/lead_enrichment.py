import ipaddress
import logging
import re
import socket
import threading
import time
from decimal import Decimal
from urllib.parse import urljoin, urlparse

import requests
from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}')
TEL_HREF_REGEX = re.compile(r'href=["\']tel:([^"\']+)["\']', re.IGNORECASE)
JSONLD_PHONE_REGEX = re.compile(r'"telephone"\s*:\s*"([^"]{7,40})"', re.IGNORECASE)
VIEWPORT_REGEX = re.compile(r'<meta[^>]+name=["\']viewport["\']', re.IGNORECASE)
HREF_REGEX = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)
DEPRECATED_TAG_REGEX = re.compile(r'<\s*(font|center|marquee|blink|frameset)\b', re.IGNORECASE)
COPYRIGHT_YEAR_REGEX = re.compile(r'(?:©|&copy;|copyright)\s*(20\d{2})', re.IGNORECASE)

IGNORED_EMAIL_DOMAINS = {
    'example.com', 'example.org', 'example.net', 'sentry.io', 'wixpress.com',
    'schema.org', 'w3.org', 'wordpress.org', 'googleapis.com', 'google.com',
}
IGNORED_EMAIL_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.css', '.js')
ROLE_EMAIL_PREFIXES = {
    'info', 'contact', 'hello', 'support', 'sales', 'admin', 'office', 'help', 'enquiry', 'inquiry'
}

SOCIAL_PATTERNS = {
    'facebook': re.compile(r'https?://(?:www\.|m\.)?(?:facebook\.com|fb\.com)/[^\s"\'<>]+', re.IGNORECASE),
    'instagram': re.compile(r'https?://(?:www\.)?instagram\.com/[^\s"\'<>]+', re.IGNORECASE),
    'linkedin': re.compile(r'https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:company|in)/[^\s"\'<>]+', re.IGNORECASE),
    'youtube': re.compile(r'https?://(?:www\.)?(?:youtube\.com/(?:channel|c|user|@)[^\s"\'<>]+|youtu\.be/[^\s"\'<>]+)', re.IGNORECASE),
}


def _is_safe_public_url(raw_url: str) -> str | None:
    """Validate URL scheme and block private/loopback/link-local hosts to prevent SSRF."""
    if not raw_url:
        return None
    candidate = str(raw_url).strip()
    if not re.match(r'^https?://', candidate, re.IGNORECASE):
        candidate = f'https://{candidate}'
    try:
        parsed = urlparse(candidate)
    except Exception:
        return None
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if host in ('localhost', '127.0.0.1', '::1', '0.0.0.0') or host.endswith('.local'):
        return None

    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
        ):
            return None
    except ValueError:
        # Hostname, resolve safely if possible
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
            for info in infos:
                addr = info[4][0]
                ip_obj = ipaddress.ip_address(addr)
                if (
                    ip_obj.is_private
                    or ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_multicast
                    or ip_obj.is_reserved
                ):
                    return None
        except OSError:
            # Let requests handle DNS failure cleanly if offline/unreachable
            pass

    return candidate


def _clean_extracted_emails(raw_emails: list[str]) -> list[str]:
    seen = set()
    cleaned = []
    for raw in raw_emails:
        em = raw.strip().lower().rstrip('.,;:')
        if '@' not in em or len(em) > 254:
            continue
        if em.endswith(IGNORED_EMAIL_EXTENSIONS):
            continue
        domain = em.split('@', 1)[1]
        if domain in IGNORED_EMAIL_DOMAINS:
            continue
        if em not in seen:
            seen.add(em)
            cleaned.append(em)
    return cleaned


def _extract_emails_from_html(html: str) -> list[str]:
    found = []
    for href in HREF_REGEX.findall(html):
        if href.lower().startswith('mailto:'):
            addr = href[7:].split('?')[0].strip()
            if addr:
                found.append(addr)
    found.extend(EMAIL_REGEX.findall(html))
    return _clean_extracted_emails(found)


def _extract_socials_from_html(html: str) -> dict:
    socials = {'facebook': None, 'instagram': None, 'linkedin': None, 'youtube': None}
    all_links = []
    for key, pattern in SOCIAL_PATTERNS.items():
        match = pattern.search(html)
        if match:
            url = match.group(0).rstrip('.,;)/')
            socials[key] = url
            all_links.append(url)
    return {
        **socials,
        'social_media_found': f'Yes ({len(all_links)})' if all_links else 'None',
        'social_media_links': ', '.join(all_links) if all_links else None,
    }


def _find_contact_page_url(base_url: str, html: str) -> str | None:
    for href in HREF_REGEX.findall(html):
        low = href.lower().strip()
        if any(tok in low for tok in ('contact', 'about-us', 'reach-us')) and not low.startswith(('mailto:', 'tel:', 'javascript:')):
            joined = urljoin(base_url, href)
            if urlparse(joined).netloc == urlparse(base_url).netloc:
                return _is_safe_public_url(joined)
    return None


def compute_lead_score(
    *,
    website_status: str | None = None,
    https: str | None = None,
    mobile_responsive: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    social_count: int = 0,
    google_rating: float | None = None,
    google_review_count: int | None = None,
) -> Decimal:
    """Compute a deterministic 0-100 lead quality score from verified signals."""
    score = 20.0  # Base score for discovered verified business
    if website_status == 'Active':
        score += 15.0
    if https == 'Yes':
        score += 10.0
    if mobile_responsive == 'Yes':
        score += 10.0
    if email:
        score += 15.0
    if phone:
        score += 10.0
    if social_count > 0:
        score += min(10.0, social_count * 3.0)
    if google_rating is not None:
        try:
            r = float(google_rating)
            if r >= 4.0:
                score += 6.0
            elif r >= 3.0:
                score += 3.0
        except (TypeError, ValueError):
            pass
    if google_review_count is not None:
        try:
            if int(google_review_count) >= 20:
                score += 4.0
        except (TypeError, ValueError):
            pass
    return Decimal(str(round(min(100.0, score), 2)))


def enrich_from_business_website(
    website_url: str | None,
    *,
    existing_phone: str | None = None,
    google_rating: float | None = None,
    google_review_count: int | None = None,
    timeout_seconds: float = 3.5,
) -> dict:
    """
    Perform compliant first-party enrichment by inspecting the business's own public website.

    Populates website audit metrics, discovered emails, social media URLs, and lead score.
    Never fabricates missing fields and degrades gracefully if the website is unreachable.
    """
    result = {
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
        'lead_score': None,
        'enrichment_error': None,
    }

    safe_url = _is_safe_public_url(website_url) if website_url else None
    if not safe_url:
        if website_url:
            result['enrichment_error'] = 'Website URL is invalid or points to a restricted host.'
        result['lead_score'] = compute_lead_score(
            phone=existing_phone,
            google_rating=google_rating,
            google_review_count=google_review_count,
        )
        return result

    headers = {'User-Agent': 'BizHyntLeadBot/1.0 (+https://bizhynt.com)'}
    start = time.monotonic()
    try:
        resp = requests.get(safe_url, headers=headers, timeout=timeout_seconds, allow_redirects=True)
        elapsed_ms = int((time.monotonic() - start) * 1000)
    except requests.RequestException as exc:
        result['website_status'] = 'Unreachable'
        result['https'] = 'Yes' if safe_url.startswith('https://') else 'No'
        result['enrichment_error'] = f'Website unreachable: {type(exc).__name__}'[:500]
        result['lead_score'] = compute_lead_score(
            website_status='Unreachable',
            https=result['https'],
            phone=existing_phone,
            google_rating=google_rating,
            google_review_count=google_review_count,
        )
        return result

    final_url = resp.url or safe_url
    is_https = final_url.lower().startswith('https://')
    result['https'] = 'Yes' if is_https else 'No'

    if 200 <= resp.status_code < 400:
        result['website_status'] = 'Active'
    elif 400 <= resp.status_code < 500:
        result['website_status'] = f'Client Error ({resp.status_code})'
    else:
        result['website_status'] = f'Server Error ({resp.status_code})'

    speed_label = 'Fast' if elapsed_ms < 800 else ('Moderate' if elapsed_ms < 2000 else 'Slow')
    result['page_speed'] = f'{speed_label} ({elapsed_ms}ms)'

    html = resp.text[:512000] if isinstance(resp.text, str) else ''
    has_viewport = bool(VIEWPORT_REGEX.search(html))
    result['mobile_responsive'] = 'Yes' if has_viewport else 'No'

    indicators = []
    if not is_https:
        indicators.append('No HTTPS')
    if not has_viewport:
        indicators.append('Missing viewport meta tag')
    if DEPRECATED_TAG_REGEX.search(html):
        indicators.append('Deprecated HTML tags')
    years = [int(y) for y in COPYRIGHT_YEAR_REGEX.findall(html)]
    if years and max(years) < 2022:
        indicators.append(f'Outdated copyright ({max(years)})')
    result['outdated_indicators'] = ', '.join(indicators) if indicators else 'None detected'

    emails = _extract_emails_from_html(html)
    if not emails:
        contact_url = _find_contact_page_url(final_url, html)
        if contact_url:
            try:
                c_resp = requests.get(
                    contact_url, headers=headers, timeout=min(2.5, timeout_seconds), allow_redirects=True
                )
                if 200 <= c_resp.status_code < 400 and isinstance(c_resp.text, str):
                    emails = _extract_emails_from_html(c_resp.text[:512000])
            except requests.RequestException:
                pass

    if emails:
        primary_email = emails[0]
        local_part = primary_email.split('@', 1)[0]
        result['email'] = primary_email
        result['all_emails'] = ', '.join(emails[:10])
        result['email_count'] = len(emails)
        result['email_source'] = 'Business Website'
        result['email_type'] = 'Role-based' if local_part in ROLE_EMAIL_PREFIXES else 'Business'

    social_data = _extract_socials_from_html(html)
    result.update(social_data)
    social_count = sum(1 for k in ('facebook', 'instagram', 'linkedin', 'youtube') if result.get(k))

    tel_matches = TEL_HREF_REGEX.findall(html)
    if not tel_matches:
        tel_matches = JSONLD_PHONE_REGEX.findall(html)
    if tel_matches:
        raw_tel = re.sub(r'[^0-9+\-()\s]', '', tel_matches[0]).strip()
        if len(re.sub(r'\D', '', raw_tel)) >= 7:
            result['website_phone'] = raw_tel[:100]

    effective_phone = result['website_phone'] or existing_phone

    result['lead_score'] = compute_lead_score(
        website_status=result['website_status'],
        https=result['https'],
        mobile_responsive=result['mobile_responsive'],
        email=result['email'],
        phone=effective_phone,
        social_count=social_count,
        google_rating=google_rating,
        google_review_count=google_review_count,
    )
    return result


def run_lead_enrichment_for_id(lead_id: int, *, force: bool = False) -> tuple[bool, str]:
    """
    Atomically claim and execute first-party website enrichment for a Lead record.

    Prevents duplicate concurrent enrichment requests and records status, timestamps,
    and failure reasons for safe retries.
    """
    from api.models import Lead

    with transaction.atomic():
        lead = Lead.objects.select_for_update().filter(id=lead_id).first()
        if not lead:
            return False, 'not_found'
        if not lead.website:
            lead.enrichment_status = 'skipped'
            lead.enrichment_error = None
            lead.save(update_fields=['enrichment_status', 'enrichment_error', 'updated_at'])
            return False, 'no_website'
        if lead.enrichment_status == 'processing':
            return False, 'already_processing'
        if lead.enrichment_status == 'completed' and not force:
            return False, 'already_completed'

        lead.enrichment_status = 'processing'
        lead.enrichment_error = None
        lead.save(update_fields=['enrichment_status', 'enrichment_error', 'updated_at'])
        website_url = lead.website
        existing_phone = lead.phone
        existing_email = lead.email
        google_rating = lead.google_rating
        google_review_count = lead.google_review_count

    try:
        enriched = enrich_from_business_website(
            website_url,
            existing_phone=existing_phone,
            google_rating=float(google_rating) if google_rating is not None else None,
            google_review_count=google_review_count,
            timeout_seconds=2.5,
        )
        failed = bool(enriched.get('enrichment_error'))
        with transaction.atomic():
            lead = Lead.objects.select_for_update().filter(id=lead_id).first()
            if not lead:
                return False, 'not_found'
            lead.website_status = enriched.get('website_status')
            lead.https = enriched.get('https')
            lead.mobile_responsive = enriched.get('mobile_responsive')
            lead.page_speed = enriched.get('page_speed')
            lead.outdated_indicators = enriched.get('outdated_indicators')
            lead.lead_score = enriched.get('lead_score')
            if not existing_email and enriched.get('email'):
                lead.email = enriched.get('email')
            if enriched.get('all_emails'):
                lead.all_emails = enriched.get('all_emails')
                lead.email_count = enriched.get('email_count')
                lead.email_source = enriched.get('email_source')
                lead.email_type = enriched.get('email_type')
            if not existing_phone and enriched.get('website_phone'):
                lead.phone = enriched.get('website_phone')
            for social_field in ('facebook', 'instagram', 'linkedin', 'youtube', 'social_media_found', 'social_media_links'):
                if enriched.get(social_field):
                    setattr(lead, social_field, enriched.get(social_field))
            lead.enrichment_status = 'failed' if failed else 'completed'
            lead.enrichment_error = enriched.get('enrichment_error')
            lead.enriched_at = timezone.now()
            lead.save()
        return not failed, lead.enrichment_status
    except Exception as exc:
        logger.warning('Lead enrichment failed for lead %s: %s', lead_id, exc)
        Lead.objects.filter(id=lead_id).update(
            enrichment_status='failed',
            enrichment_error=str(exc)[:500],
            enriched_at=timezone.now(),
        )
        return False, 'failed'


def spawn_background_enrichment(lead_id: int) -> bool:
    """Launch non-blocking background enrichment if enabled; returns whether thread started."""
    if not getattr(settings, 'ENABLE_ASYNC_ENRICHMENT_THREADS', True):
        return False

    def _worker():
        try:
            close_old_connections()
            run_lead_enrichment_for_id(lead_id, force=False)
        finally:
            close_old_connections()

    t = threading.Thread(target=_worker, name=f'lead-enrich-{lead_id}', daemon=True)
    t.start()
    return True
