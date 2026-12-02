"""Reviewed oracle of the business owner's authority and its documented exclusions.

Shared by two independent proofs:

* ``tests/architecture/test_owner_authority_coverage.py`` (pure): every tenant
  capability an employee or the assistant can use is in the owner's default
  authority (so it can be held and delegated) or in an explicit, reasoned exclusion;
  every command is classified for agents or in an explicit, reasoned exclusion.
* ``tests/db/test_initial_controller_policy.py`` (PostgreSQL): the immutable
  ``tenant-controller-v11`` manifest equals ``V11_ADDED`` on top of v10 and the
  ``tenant-controller-v12`` manifest equals ``V12_ADDED`` on top of v11 and the
  ``tenant-controller-v13`` manifest equals ``V13_ADDED`` on top of v12 and the
  ``tenant-controller-v14`` manifest equals ``V14_ADDED`` on top of v13 and the
  ``tenant-controller-v15`` manifest equals ``V15_ADDED`` on top of v14 and the
  ``tenant-controller-v16`` manifest equals ``V16_ADDED`` on top of v15 and the
  ``tenant-controller-v17`` manifest equals ``V17_ADDED`` on top of v16 and the
  ``tenant-controller-v18`` manifest equals ``V18_ADDED`` on top of v17 and the
  ``tenant-controller-v19`` manifest equals ``V19_ADDED`` on top of v18 and the
  ``tenant-controller-v20`` manifest equals ``V20_ADDED`` on top of v19 and the
  ``tenant-controller-v21`` manifest equals ``V21_ADDED`` on top of v20.

Written by hand from the owner decision of 2026-11-10 («el asistente trabaja como el
personal»; restrictions are opt-in), never computed from the registry or migrations.
A new registry capability therefore fails the architecture proof until someone
decides, here, whether the owner holds it.
"""

CURRENT_OWNER_POLICY = "tenant-controller-v21"

# Root-control grants every root receives from provisioning itself, outside the policy.
ROOT_CONTROL_GRANTS = frozenset(
    {
        "agent.manage_authority",
        "agent.provision",
        "agent.suspend",
        "identity.bind",
        "staff.invite",
        "staff.manage_authority",
        "staff.manage_membership",
        "staff.read",
    }
)

V10_GRANTS = frozenset(
    {
        # v1-v5
        "agent.policy.read",
        "agent.manage_policy",
        "agent.read",
        "integration.provision",
        "integration.read",
        "integration.manage_authority",
        "integration.suspend",
        "delegation.create",
        "delegation.revoke",
        "organization.bootstrap",
        "catalog.manage",
        "booking.manage_supply",
        "discovery.manage",
        "onboarding.read",
        "business.get_info",
        "catalog.search_offerings",
        "catalog.get_offering_details",
        "parties.register",
        "parties.lookup",
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.cancel",
        "appointments.reschedule",
        "appointments.subject_override",
        "appointments.day_board",
        "authority.read_self",
        "controller_policy_upgrade",
        "authority.inspect_resource",
        # v6
        "booking.read_supply",
        "catalog.read_configuration",
        "communications.read_configuration",
        "requests.create_definition",
        "requests.publish_definition_version",
        "requests.set_definition_active",
        "requests.read_definitions",
        "requests.read_inbox",
        "communications.configure",
        "requests.submit",
        "requests.read",
        "requests.cancel",
        "requests.party_override",
        # v7, v8
        "queue.read_configuration",
        "staff.propose_invitation",
        # v9
        "queue.configure",
        "queue.list",
        "queue.staff_read",
        "queue.check_in",
        "queue.call_next",
        "queue.skip",
        "queue.mark_no_show",
        "queue.operator_select",
        "queue.recall_hold",
        "queue.release_recall_hold",
        "service_session.start",
        "service_session.complete",
        "appointments.confirm_attendance",
        "appointments.record_arrival_estimate",
        "organization.manage_profile",
        # v10
        "appointments.annotate",
    }
)

# v11 (migration 0017): routine staff work found missing by the 2026-11-10 audit.
V11_ADDED = frozenset(
    {
        "parties.rename",
        "parties.rollback_identity",
        "parties.read_revisions",
        "parties.add_contact_point",
        "parties.deactivate_contact_point",
        "parties.confirm_contact_point",
        "parties.classify_contact_point",
        "parties.add_document",
        "parties.add_administrative_identifier",
        "parties.lookup_administrative_identifier",
        "parties.read_relationships",
        "parties.manage_relationships",
        "parties.deactivate",
        "appointments.read_own",
        "waitlist.join",
        "waitlist.leave",
        "waitlist.read",
        "waitlist.read_own",
        "waitlist.accept_offer",
        "waitlist.decline_offer",
        "requests.request_third_party_consent",
        "requests.respond_third_party_consent",
        "requests.read_third_party_consent",
        "service_session.pause",
        "service_session.resume",
        "service_session.read",
        "queue.staff_history_read",
        "resource_activity.start",
        "resource_activity.end",
        "resource_activity.read",
        "live_capacity.read",
        "live_capacity.customer_read",
        "live_capacity.evaluate_intake",
        "live_capacity.configure_estimate",
        "live_capacity.configure_scope",
        "workload.list",
        "workload.create",
        "workload.update",
        "workload.deactivate",
        "queue.classify_expected_workload",
        "communications.read_summary",
        "staff.manage_own_admin_contact",
        "staff.confirm_own_admin_contact",
        "identity.binding.read",
    }
)

# v12 (migration 0019): third-party authority, owner decisions of 2026-11-10 (the clinic
# registers a minor's guardian; the holder authorizes another adult from their own
# number; unanswered requests go to staff; the agent attests the sender, not override).
V12_ADDED = frozenset(
    {
        "channels.attest_inbound_contact",
        "parties.manage_representations",
        "parties.authorize_representative",
        "parties.read_own_representations",
        "requests.list_unanswered_third_party_consent",
        "requests.review_third_party_consent",
    }
)

# v13 (migration 0022): T2/T3, owner decisions of 2026-11-10 (patient data between clinics
# only with the patient's «sí» from their own number; cédula and insurance by a one-time
# secure link, never in chat).
V13_ADDED = frozenset(
    {
        "identity_exchange.subject_lookup",
        "identity_exchange.subject_consent",
        "parties.issue_intake_link",
    }
)

# v14 (migration 0025): owner request 2026-11-11 («esta cita es de otra persona»: staff
# move it to the right patient) and T4 of 2026-11-10 (closed day: held alternatives,
# paced offers, staff call list).
V14_ADDED = frozenset(
    {
        "appointments.change_subject",
        "appointments.closure_offers_start",
        "appointments.closure_offers_read",
        "appointments.closure_offers_manage",
    }
)

# v15 (migration 0027): owner request 2026-11-11 (design ``fila``): the assistant takes,
# reads, arrives and gives up the client's turn from the client's own number, and the
# owner configures a queue's turn policy.
V15_ADDED = frozenset(
    {
        "queue.join",
        "queue.status",
        "queue.leave",
        "queue.read_own",
        "queue.arrive",
        "queue.configure_policy",
    }
)

# v16 (migration 0032): owner request 2026-11-11 (F7g): the front desk moves a turn and
# marks urgent, preferential (Ley 352-98 / Ley 5-13) and visitor turns.
V16_ADDED = frozenset({"queue.place", "queue.set_priority"})

# v17 (migration 0034): live test as the secretary 2026-11-11: a called patient who is not
# at the desk goes back to the waiting line without losing their place.
V17_ADDED = frozenset({"queue.return_to_waiting"})

# v18 (migration 0037): owner request 2026-11-12 (cobros §5): receivables ingested by the
# billing integration, payment reminders, staff settle and the holder's own read.
V18_ADDED = frozenset(
    {
        "receivables.ingest",
        "receivables.read",
        "receivables.read_own",
        "receivables.manage",
        "receivables.configure",
    }
)

# v19 (migration 0042): owner request 2026-11-12 (notificaciones N2): a client opts out of a
# notice category by chat (holder) and staff read or record a client's choice.
V19_ADDED = frozenset(
    {
        "communications.preferences_read_own",
        "communications.preferences_set_own",
        "communications.preferences_read",
        "communications.preferences_manage",
    }
)

# v20 (migration 0054, ADR 0030): owner decision 2026-11-14 (the complete arrival-order
# queue): sessions (tandas), notice that a session starts late, the desk giving a patient
# a turn by phone (today or a later day) and the queue metrics.
V20_ADDED = frozenset(
    {
        "queue.configure_sessions",
        "queue.report_delay",
        "queue.issue_turn",
        "queue.read_metrics",
    }
)

# v21 (migration 0061): owner decision 2026-11-26 (waiting-room screen): the PII-free
# display read, held delegable so the owner can give it alone to the screen's
# integration credential.
V21_ADDED = frozenset({"queue.display_read"})

CURRENT_OWNER_AUTHORITY = (
    V10_GRANTS
    | V11_ADDED
    | V12_ADDED
    | V13_ADDED
    | V14_ADDED
    | V15_ADDED
    | V16_ADDED
    | V17_ADDED
    | V18_ADDED
    | V19_ADDED
    | V20_ADDED
    | V21_ADDED
    | ROOT_CONTROL_GRANTS
)

# Runtime tenant capabilities deliberately NOT in the owner's default authority.
OWNER_AUTHORITY_EXCLUSIONS: dict[str, str] = {
    "staff.plan_authority": "satisfied by staff.manage_authority (root control grant)",
    "identity.link_self": "links the caller's own login; self-service, never delegated",
    "parties.verify_contact_possession": (
        "AUTHORITY_CHANGE: a verified number may act for the client; owner decision pending"
    ),
    "identity_exchange.publish": "cross-tenant portable identity; privacy decision pending",
    "identity_exchange.match": "cross-tenant portable identity; privacy decision pending",
    "identity_exchange.adopt": "cross-tenant portable identity; privacy decision pending",
    "operational_recovery.read": "recovery bundle; owner decision pending (mass impact)",
    "operational_recovery.propose": "recovery bundle; owner decision pending (mass impact)",
    "operational_recovery.execute": (
        "mass reschedule/cancel and patient communication; owner decision pending"
    ),
    "operational_recovery.configure_autonomy": (
        "lets automation act without a human; owner decision pending"
    ),
    "operational_copilot.read": "historical surface, being replaced by the operation gateway",
    "operational_copilot.interpret": "historical surface, being replaced",
    "operational_copilot.execute": "historical surface, being replaced",
    "queue.manage_intake": "no HTTP operation exposes it",
    "reminders.create_plan": "subject-only; staff override is not runtime available",
    "reminders.cancel_plan": "subject-only; staff override is not runtime available",
    "reminders.read": "subject-only; staff override is not runtime available",
}

# Runtime tenant COMMANDS that stay unclassified (an AGENT can never execute them).
AGENT_UNCLASSIFIED_COMMANDS: dict[str, str] = {
    "parties.confirm_contact_point": "verification is monotone; only a human operator attests",
    "parties.deactivate": "hides the client record from every lookup; owner decision pending",
    "communications.configure": (
        "standing agent: patient-notice policy (anti-ban, quiet hours); owner decides"
        "; admissible only under a staff delegation (delegated_execution.py)"
    ),
    "discovery.manage": "public marketplace publication; owner decides",
    "identity_exchange.publish": "cross-tenant identity",
    "identity_exchange.match": "cross-tenant identity",
    "identity_exchange.adopt": "cross-tenant identity",
    "queue.configure": (
        "standing agent: queue setup; owner decision pending"
        "; admissible only under a staff delegation (delegated_execution.py)"
    ),
    "queue.call_next": (
        "standing agent: physical front-desk action; owner decision pending"
        "; admissible only under a staff delegation (delegated_execution.py)"
    ),
    "queue.skip": (
        "standing agent: physical front-desk action; owner decision pending"
        "; admissible only under a staff delegation (delegated_execution.py)"
    ),
    "queue.mark_no_show": (
        "standing agent: consequences for the client; owner decision pending"
        "; admissible only under a staff delegation (delegated_execution.py)"
    ),
    "queue.operator_select": (
        "standing agent: physical front-desk action; owner decision pending"
        "; admissible only under a staff delegation (delegated_execution.py)"
    ),
    "queue.return_to_waiting": (
        "standing agent: physical front-desk action (un-calling); owner decision pending"
        "; admissible only under a staff delegation (delegated_execution.py)"
    ),
    "queue.classify_expected_workload": "semantics not reviewed for agents",
    "queue.manage_intake": "no HTTP operation",
    "service_session.start": "professional's own floor action",
    "service_session.complete": "professional's own floor action",
    "service_session.pause": "professional's own floor action",
    "service_session.resume": "professional's own floor action",
    "resource_activity.start": "professional's own floor action",
    "resource_activity.end": "professional's own floor action",
    "live_capacity.configure_estimate": "configuration; owner decision pending",
    "live_capacity.configure_scope": "configuration; owner decision pending",
    "workload.create": "configuration; owner decision pending",
    "workload.update": "configuration; owner decision pending",
    "workload.deactivate": "configuration; owner decision pending",
    "operational_recovery.propose": "mass impact; owner decision pending",
    "operational_recovery.execute": "mass impact; owner decision pending",
    "operational_recovery.configure_autonomy": "autonomy over authority; never for agents",
    "operational_copilot.interpret": "historical surface",
    "operational_copilot.execute": "historical surface",
    "reminders.create_plan": "subject-only; not in owner authority",
    "reminders.cancel_plan": "subject-only; not in owner authority",
    "requests.review_third_party_consent": (
        "HUMAN staff follow-up of unanswered requests; the patient assistant never closes them"
    ),
    "staff.manage_own_admin_contact": "a HUMAN staff member's own admin contact",
    "staff.confirm_own_admin_contact": "a HUMAN staff member's own admin contact",
    "receivables.ingest": "the billing system's INTEGRATION writes receivables, not assistants",
}
