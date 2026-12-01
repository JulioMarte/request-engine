"""The platform's default local clock (round-3 audit 2026-12-01).

Used only when neither a Location nor its organization names a timezone, so "today",
quiet hours and notice times are never judged in UTC by one module and in local time by
another. Every organization the platform serves today is in the Dominican Republic. The
PostgreSQL helper ``request_engine.service_queue_timezone`` falls back to the same value
(migration ``0065_platform_default_timezone``).
"""

PLATFORM_DEFAULT_TIMEZONE = "America/Santo_Domingo"
