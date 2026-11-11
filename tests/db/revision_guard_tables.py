# Frozen set of revision-managed aggregates that must install a
# ``*_revision_step`` guard trigger. Every entry tracks an accepted, reviewed
# migration that joined the aggregate to the V3 revision-guard protocol.

REVISION_GUARD_TABLES = {
    "representations",
    "requests",
    "capacity_holds",
    "reservations",
    "reservation_attendance",
    "service_classifications",
    "offering_service_classifications",
    "booking_context_terms",
    "discovery_publications",
    "resource_public_profiles",
    "resource_location_assignments",
    "service_queues",
    # 0004: Offering label compare-and-set (catalog_offering_update).
    "offerings",
    "queue_entries",
    "waitlist_entries",
    "slot_opportunities",
    "slot_offers",
    "communication_tasks",
    "reminder_plans",
    # 0009/0010: client-to-client Representation revocation and the third-party
    # consent envelope lifecycle.
    "party_representations",
    "third_party_consent_requests",
    # 0016: organization quiet hours for patient notices (optimistic revision).
    "organization_quiet_hours",
    # 0026: a queue's owner turn policy (optimistic revision).
    "service_queue_policies",
}
