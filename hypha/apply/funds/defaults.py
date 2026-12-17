from datetime import datetime, time

from django.utils import timezone


def default_round_end_datetime():
    """Default a round deadline to the end of today in the active timezone."""
    end_of_today = datetime.combine(timezone.localdate(), time.max)
    return timezone.make_aware(end_of_today, timezone.get_current_timezone())
