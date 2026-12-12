from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from api.helpers import create_audit_log, paginate_queryset, present_lead_summary, safe_user
from api.models import GoogleApiUsageLog, Lead, LeadLimitSettings, User, UserLeadLimit, WeeklyLeadUsage
from api.permissions import IsSuperAdminUser
from api.services.lead_limits import (
    ensure_user_limit,
    format_weekly_usage,
    get_default_weekly_limit,
    get_user_weekly_usage_summary,
    get_week_bounds_ist,
    materialize_missing_user_limits,
)


def _parse_non_negative_limit(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0 or parsed > 100000:
        return None
    return parsed


class AdminLeadLimitsListView(APIView):
    """List users along with their assigned weekly limits and current-week consumption."""

    permission_classes = [IsSuperAdminUser]

    def get(self, request):
        search = (request.query_params.get('search') or '').strip()
        role_filter = (request.query_params.get('role') or '').strip()
        week_start_date, _, next_reset_ist = get_week_bounds_ist()
        default_limit = get_default_weekly_limit()

        qs = User.objects.filter(role__in=['lead_user', 'admin'])
        if role_filter in ('lead_user', 'admin'):
            qs = qs.filter(role=role_filter)
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(email__icontains=search))

        qs = qs.select_related('lead_limit', 'lead_limit__updated_by').order_by('name', 'id')
        users, pagination = paginate_queryset(qs, request, default_page_size=25, max_page_size=100)
        user_ids = [u.id for u in users]

        usage_map = {}
        last_activity_map = {}
        if user_ids:
            for row in WeeklyLeadUsage.objects.filter(
                user_id__in=user_ids, week_start_date=week_start_date
            ).values('user_id', 'used_count', 'updated_at'):
                usage_map[row['user_id']] = int(row['used_count'])
                if row['updated_at']:
                    last_activity_map[row['user_id']] = row['updated_at']

            for row in (
                Lead.objects.filter(assigned_to_id__in=user_ids)
                .values('assigned_to_id')
                .annotate(last_lead_at=Max('updated_at'))
            ):
                uid = row['assigned_to_id']
                lead_dt = row['last_lead_at']
                if lead_dt and (uid not in last_activity_map or lead_dt > last_activity_map[uid]):
                    last_activity_map[uid] = lead_dt

        items = []
        for u in users:
            limit_obj = getattr(u, 'lead_limit', None)
            weekly_limit = int(limit_obj.weekly_limit) if limit_obj else default_limit
            used = usage_map.get(u.id, 0)
            remaining = max(0, weekly_limit - used)
            last_act = last_activity_map.get(u.id) or (limit_obj.updated_at if limit_obj else None)
            items.append({
                'userId': u.id,
                'name': u.name,
                'email': u.email,
                'role': u.role,
                'isActive': bool(u.is_active),
                'weeklyLimit': weekly_limit,
                'used': used,
                'remaining': remaining,
                'lastActivityAt': last_act.isoformat() if last_act else None,
                'lastLimitUpdate': limit_obj.updated_at.isoformat() if limit_obj and limit_obj.updated_at else None,
                'updatedBy': safe_user(limit_obj.updated_by) if limit_obj and limit_obj.updated_by else None,
            })

        return Response({
            'success': True,
            'defaultWeeklyLimit': default_limit,
            'weekStart': week_start_date.isoformat(),
            'resetAt': next_reset_ist.isoformat(),
            'pagination': pagination,
            'total': pagination['total'],
            'page': pagination['page'],
            'pageSize': pagination['pageSize'],
            'totalPages': pagination['totalPages'],
            'users': items,
        })


class AdminLeadLimitDetailView(APIView):
    """Retrieve or update an individual user's weekly lead limit (preserving weekly usage)."""

    permission_classes = [IsSuperAdminUser]

    def get(self, request, user_id):
        target = User.objects.filter(id=user_id, role__in=['lead_user', 'admin']).first()
        if not target:
            return Response({'success': False, 'message': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        week_start_date, week_start_dt_ist, next_reset_ist = get_week_bounds_ist()
        limit_obj = ensure_user_limit(target)
        usage = get_user_weekly_usage_summary(target)

        weekly_limit = usage['weekly_limit']
        used = usage['used']
        usage_pct = round(min(100.0, (used / weekly_limit) * 100), 1) if weekly_limit > 0 else (100.0 if used > 0 else 0.0)

        previous_weeks = [
            {
                'weekStart': row.week_start_date.isoformat(),
                'used': int(row.used_count),
                'updatedAt': row.updated_at.isoformat() if row.updated_at else None,
            }
            for row in WeeklyLeadUsage.objects.filter(
                user_id=target.id, week_start_date__lt=week_start_date
            ).order_by('-week_start_date')[:8]
        ]

        recent_leads_qs = (
            Lead.objects.filter(
                Q(assigned_to_id=target.id) | Q(created_by_id=target.id),
            )
            .select_related('domain_type', 'assigned_to', 'created_by')
            .order_by('-created_at')[:10]
        )
        recent_saved_leads = [present_lead_summary(l) for l in recent_leads_qs]

        return Response({
            'success': True,
            'user': safe_user(target),
            'weeklyLimit': weekly_limit,
            'used': used,
            'remaining': usage['remaining'],
            'usagePercentage': usage_pct,
            'weekStart': week_start_date.isoformat(),
            'weekStartAt': week_start_dt_ist.isoformat(),
            'resetAt': next_reset_ist.isoformat(),
            'lastLimitUpdate': limit_obj.updated_at.isoformat() if limit_obj.updated_at else None,
            'previousWeeks': previous_weeks,
            'recentSavedLeads': recent_saved_leads,
        })

    def patch(self, request, user_id):
        target = User.objects.filter(id=user_id, role__in=['lead_user', 'admin']).first()
        if not target:
            return Response({'success': False, 'message': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        data = request.data if isinstance(request.data, dict) else {}
        raw_limit = data.get('weeklyLimit') if 'weeklyLimit' in data else data.get('weekly_limit')
        new_limit = _parse_non_negative_limit(raw_limit)
        if new_limit is None:
            return Response(
                {'success': False, 'message': 'Weekly limit must be an integer between 0 and 100000.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        week_start_date, _, next_reset_ist = get_week_bounds_ist()
        with transaction.atomic():
            limit_obj = ensure_user_limit(target)
            limit_obj = UserLeadLimit.objects.select_for_update().get(id=limit_obj.id)
            old_limit = int(limit_obj.weekly_limit)
            limit_obj.weekly_limit = new_limit
            limit_obj.updated_by = request.user
            limit_obj.save(update_fields=['weekly_limit', 'updated_by', 'updated_at'])

            usage_obj = WeeklyLeadUsage.objects.filter(
                user_id=target.id, week_start_date=week_start_date
            ).first()
            used = int(usage_obj.used_count) if usage_obj else 0

            create_audit_log(
                actor_id=request.user.id,
                entity_type='user_lead_limit',
                entity_id=target.id,
                action='user_lead_limit_updated',
                old_value={'weeklyLimit': old_limit},
                new_value={'weeklyLimit': new_limit, 'usedPreserved': used},
            )

        usage_summary = format_weekly_usage(new_limit, used, next_reset_ist, week_start_date)
        return Response({
            'success': True,
            'message': 'User weekly lead limit updated successfully.',
            'userId': target.id,
            'weeklyLimit': new_limit,
            'used': usage_summary['used'],
            'remaining': usage_summary['remaining'],
            'resetAt': usage_summary['reset_at'],
            'lastLimitUpdate': limit_obj.updated_at.isoformat() if limit_obj.updated_at else None,
        })


class AdminDefaultLeadLimitView(APIView):
    """View or update the global default weekly lead limit for newly created users."""

    permission_classes = [IsSuperAdminUser]

    def get(self, request):
        settings_obj, _ = LeadLimitSettings.objects.get_or_create(
            id=1, defaults={'default_weekly_limit': 15}
        )
        return Response({
            'success': True,
            'defaultWeeklyLimit': int(settings_obj.default_weekly_limit),
            'updatedAt': settings_obj.updated_at.isoformat() if settings_obj.updated_at else None,
        })

    def patch(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        raw_limit = (
            data.get('defaultWeeklyLimit')
            if 'defaultWeeklyLimit' in data
            else data.get('default_weekly_limit')
        )
        new_default = _parse_non_negative_limit(raw_limit)
        if new_default is None:
            return Response(
                {'success': False, 'message': 'Default weekly limit must be an integer between 0 and 100000.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            settings_obj, _ = LeadLimitSettings.objects.select_for_update().get_or_create(
                id=1, defaults={'default_weekly_limit': 15}
            )
            old_default = int(settings_obj.default_weekly_limit)

            # Ensure all existing users retain the prior limit before changing the default
            materialize_missing_user_limits(old_default)

            settings_obj.default_weekly_limit = new_default
            settings_obj.updated_by = request.user
            settings_obj.save(update_fields=['default_weekly_limit', 'updated_by', 'updated_at'])

            create_audit_log(
                actor_id=request.user.id,
                entity_type='lead_limit_settings',
                entity_id=settings_obj.id,
                action='default_lead_limit_updated',
                old_value={'defaultWeeklyLimit': old_default},
                new_value={'defaultWeeklyLimit': new_default},
            )

        return Response({
            'success': True,
            'message': 'Default weekly lead limit updated successfully.',
            'defaultWeeklyLimit': int(settings_obj.default_weekly_limit),
            'updatedAt': settings_obj.updated_at.isoformat() if settings_obj.updated_at else None,
        })


class AdminLeadUsageStatsView(APIView):
    """
    Super Admin monitoring endpoint for weekly lead consumption, exhausted users,
    top consumers, and Google Places API cost tracking.
    """

    permission_classes = [IsSuperAdminUser]

    def get(self, request):
        week_start_date, week_start_dt_ist, next_reset_ist = get_week_bounds_ist()
        default_limit = get_default_weekly_limit()

        total_registered_users = User.objects.filter(role__in=['lead_user', 'admin']).count()

        usages_this_week = list(
            WeeklyLeadUsage.objects.filter(week_start_date=week_start_date)
            .select_related('user', 'user__lead_limit')
            .order_by('-used_count', 'user_id')
        )

        total_leads_saved_this_week = sum(int(u.used_count) for u in usages_this_week)

        exhausted_users = []
        top_consumers = []
        for u_row in usages_this_week:
            u = u_row.user
            if not u or u.role not in ('lead_user', 'admin'):
                continue
            limit_obj = getattr(u, 'lead_limit', None)
            assigned_limit = int(limit_obj.weekly_limit) if limit_obj else default_limit
            used = int(u_row.used_count)
            remaining = max(0, assigned_limit - used)
            entry = {
                'userId': u.id,
                'name': u.name,
                'email': u.email,
                'role': u.role,
                'weeklyLimit': assigned_limit,
                'used': used,
                'remaining': remaining,
            }
            if used >= assigned_limit:
                exhausted_users.append(entry)
            if used > 0 and len(top_consumers) < 10:
                top_consumers.append(entry)

        # Also check any user with explicit limit == 0 who hasn't saved yet
        seen_exhausted_ids = {item['userId'] for item in exhausted_users}
        zero_limit_users = UserLeadLimit.objects.filter(
            weekly_limit=0, user__role__in=['lead_user', 'admin']
        ).select_related('user')
        for zl in zero_limit_users:
            if zl.user_id not in seen_exhausted_ids:
                exhausted_users.append({
                    'userId': zl.user.id,
                    'name': zl.user.name,
                    'email': zl.user.email,
                    'role': zl.user.role,
                    'weeklyLimit': 0,
                    'used': 0,
                    'remaining': 0,
                })

        # Google API usage and estimated expenditure monitoring
        all_api_agg = GoogleApiUsageLog.objects.aggregate(
            total_requests=Count('id'),
            failed_requests=Count('id', filter=Q(success=False)),
            estimated_cost_usd=Sum('estimated_cost_usd'),
        )
        week_api_agg = GoogleApiUsageLog.objects.filter(
            created_at__gte=week_start_dt_ist
        ).aggregate(
            requests_this_week=Count('id'),
            failed_this_week=Count('id', filter=Q(success=False)),
            cost_this_week_usd=Sum('estimated_cost_usd'),
        )
        by_endpoint = list(
            GoogleApiUsageLog.objects.values('endpoint_type', 'sku_tier')
            .annotate(
                requests=Count('id'),
                failed=Count('id', filter=Q(success=False)),
                estimatedCostUsd=Sum('estimated_cost_usd'),
            )
            .order_by('-requests')
        )
        for row in by_endpoint:
            row['estimatedCostUsd'] = float(row['estimatedCostUsd'] or 0)

        recent_errors = [
            {
                'id': log.id,
                'endpointType': log.endpoint_type,
                'skuTier': log.sku_tier,
                'httpStatus': log.http_status,
                'errorMessage': log.error_message,
                'createdAt': log.created_at.isoformat() if log.created_at else None,
            }
            for log in GoogleApiUsageLog.objects.filter(success=False).order_by('-created_at')[:10]
        ]

        return Response({
            'success': True,
            'defaultWeeklyLimit': default_limit,
            'weekStart': week_start_date.isoformat(),
            'resetAt': next_reset_ist.isoformat(),
            'totalRegisteredUsers': total_registered_users,
            'totalLeadsSavedThisWeek': total_leads_saved_this_week,
            'exhaustedUsersCount': len(exhausted_users),
            'exhaustedUsers': exhausted_users,
            'topConsumers': top_consumers,
            'googleApiUsage': {
                'totalRequests': all_api_agg['total_requests'] or 0,
                'failedRequests': all_api_agg['failed_requests'] or 0,
                'estimatedCostUsd': float(all_api_agg['estimated_cost_usd'] or 0),
                'requestsThisWeek': week_api_agg['requests_this_week'] or 0,
                'failedThisWeek': week_api_agg['failed_this_week'] or 0,
                'estimatedCostThisWeekUsd': float(week_api_agg['cost_this_week_usd'] or 0),
                'breakdown': by_endpoint,
                'recentErrors': recent_errors,
            },
        })
