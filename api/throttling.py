from django.conf import settings as django_settings
from rest_framework.throttling import ScopedRateThrottle


class UserScopedRateThrottle(ScopedRateThrottle):
    """
    User-isolated DRF ScopedRateThrottle.

    Reads throttle rates dynamically from `settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']`
    and keys authenticated requests strictly by `user.id` so heavy usage by one user
    never throttles other users.
    """

    def get_rate(self):
        rates = getattr(django_settings, 'REST_FRAMEWORK', {}).get('DEFAULT_THROTTLE_RATES', {})
        if self.scope in rates:
            return rates[self.scope]
        return super().get_rate()

    def get_cache_key(self, request, view):
        if not self.scope:
            return None
        user = getattr(request, 'user', None)
        if user and getattr(user, 'is_authenticated', False) and getattr(user, 'id', None):
            ident = f'user_{user.id}'
        else:
            ident = self.get_ident(request)
        return self.cache_format % {'scope': self.scope, 'ident': ident}
