# Approved synchronous Python dependency directions. An allowed edge still has to
# use the target module's contracts surface; it is permission, not ownership.
# New business modules must be added here deliberately; the dependency-policy test
# discovers the module inventory so an unlisted module cannot escape fitness checks.

MODULE_DEPENDENCY_POLICY: dict[str, frozenset[str]] = {
    "tenancy": frozenset(),
    "platform_configuration": frozenset(),
    "catalog": frozenset(),
    # requests -> booking: the third-party consent envelope executes the holder's
    # consented cancel/reschedule through booking.contracts.consented_changes.
    "requests": frozenset({"booking", "tenancy"}),
    "booking": frozenset({"catalog", "tenancy"}),
    "queue": frozenset({"booking", "tenancy"}),
    "communications": frozenset({"booking", "platform_configuration"}),
    "discovery": frozenset({"booking"}),
    "delivery": frozenset(),
    "live_capacity": frozenset({"booking", "delivery", "queue"}),
    "operational_recovery": frozenset(
        {"booking", "catalog", "communications", "live_capacity", "queue"}
    ),
    "operational_copilot": frozenset(
        {
            "booking",
            "catalog",
            "discovery",
            "live_capacity",
            "operational_recovery",
            "queue",
            "tenancy",
        }
    ),
    "onboarding": frozenset({"booking", "catalog", "communications", "queue", "tenancy"}),
    # Payment reminders (N1): Receivables opens/stops its reminder occurrence through
    # communications.contracts.notification_programs IN its own transaction (atomic stop
    # on paid/cancelled/opt-out) and implements the SubjectDueCheck for ``Receivable``.
    "receivables": frozenset({"communications"}),
}

FRAMEWORK_OR_INFRA_PREFIXES = (
    "asyncpg",
    "fastapi",
    "psycopg",
    "sqlalchemy",
)
