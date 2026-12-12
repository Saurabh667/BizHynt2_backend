from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.utils import timezone

from api.models import LeadLimitSettings, User, UserLeadLimit, WeeklyLeadUsage

IST = ZoneInfo('Asia/Kolkata')
DEFAULT_WEEKLY_LIMIT_FALLBACK = 15


def get_week_bounds_ist(now=None):
    """
    Compute the current weekly cycle in IST (Monday 00:00:00+05:30 to next Monday 00:00:00+05:30).

    Returns (week_start_date, week_start_dt_ist, next_reset_dt_ist).
    """
    ref = now if now is not None else timezone.now()
    if timezone.is_naive(ref):
        ref = ref.replace(tzinfo=timezone.utc)
    now_ist = ref.astimezone(IST)
    monday_ist = (now_ist - timedelta(days=now_ist.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    next_monday_ist = monday_ist + timedelta(days=7)
    return monday_ist.date(), monday_ist, next_monday_ist


def get_default_weekly_limit() -> int:
    """Return the global default weekly lead allowance (defaults to 15)."""
    settings_obj = LeadLimitSettings.objects.order_by('id').first()
    if settings_obj:
        return int(settings_obj.default_weekly_limit)
    try:
        settings_obj, _ = LeadLimitSettings.objects.get_or_create(
            id=1,
            defaults={'default_weekly_limit': DEFAULT_WEEKLY_LIMIT_FALLBACK},
        )
        return int(settings_obj.default_weekly_limit)
    except IntegrityError:
        settings_obj = LeadLimitSettings.objects.order_by('id').first()
        return int(settings_obj.default_weekly_limit) if settings_obj else DEFAULT_WEEKLY_LIMIT_FALLBACK


def ensure_user_limit(user, default_limit=None) -> UserLeadLimit:
    """Return or safely create a UserLeadLimit record for a user using the current default."""
    limit_obj = UserLeadLimit.objects.filter(user_id=user.id).first()
    if limit_obj:
        return limit_obj
    resolved_default = default_limit if default_limit is not None else get_default_weekly_limit()
    try:
        with transaction.atomic():
            limit_obj, _ = UserLeadLimit.objects.get_or_create(
                user=user,
                defaults={'weekly_limit': resolved_default},
            )
            return limit_obj
    except IntegrityError:
        return UserLeadLimit.objects.get(user=user)


def ensure_weekly_usage(user, week_start_date=None) -> WeeklyLeadUsage:
    """Return or safely create the WeeklyLeadUsage record for the given IST week."""
    if week_start_date is None:
        week_start_date, _, _ = get_week_bounds_ist()
    usage_obj = WeeklyLeadUsage.objects.filter(
        user_id=user.id, week_start_date=week_start_date
    ).first()
    if usage_obj:
        return usage_obj
    try:
        with transaction.atomic():
            usage_obj, _ = WeeklyLeadUsage.objects.get_or_create(
                user=user,
                week_start_date=week_start_date,
                defaults={'used_count': 0},
            )
            return usage_obj
    except IntegrityError:
        return WeeklyLeadUsage.objects.get(user=user, week_start_date=week_start_date)


def materialize_missing_user_limits(limit_value: int) -> int:
    """
    Assign `limit_value` to all existing users who do not yet have a UserLeadLimit row.

    Called before changing the global default so existing users retain the prior limit
    while only newly created users receive the new default.
    """
    existing_ids = set(UserLeadLimit.objects.values_list('user_id', flat=True))
    missing_ids = [
        uid for uid in User.objects.values_list('id', flat=True) if uid not in existing_ids
    ]
    if not missing_ids:
        return 0
    objs = [UserLeadLimit(user_id=uid, weekly_limit=limit_value) for uid in missing_ids]
    UserLeadLimit.objects.bulk_create(objs, ignore_conflicts=True)
    return len(objs)


def format_weekly_usage(weekly_limit: int, used: int, next_reset_ist: datetime, week_start_date):
    remaining = max(0, int(weekly_limit) - int(used))
    return {
        'weekly_limit': int(weekly_limit),
        'limit': int(weekly_limit),
        'used': int(used),
        'remaining': remaining,
        'week_start': week_start_date.isoformat(),
        'reset_at': next_reset_ist.isoformat(),
    }


def get_user_weekly_usage_summary(user, now=None) -> dict:
    """Compute a user's current weekly allowance, usage, remaining credits, and reset timestamp."""
    week_start_date, _, next_reset_ist = get_week_bounds_ist(now=now)
    limit_obj = ensure_user_limit(user)
    usage_obj = WeeklyLeadUsage.objects.filter(
        user_id=user.id, week_start_date=week_start_date
    ).first()
    used = int(usage_obj.used_count) if usage_obj else 0
    return format_weekly_usage(limit_obj.weekly_limit, used, next_reset_ist, week_start_date)
