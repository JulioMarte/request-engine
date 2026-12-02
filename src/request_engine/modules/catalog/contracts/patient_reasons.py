"""Patient-facing reason codes for a business change (closed vocabulary, never text).

When the business cancels or moves an appointment, or closes a day / blocks a provider
over booked appointments, the operator may say WHY in terms the patient may be told.
The reason is a code from this closed list; the notice template turns it into words.
The free-text ``reason`` those commands also accept is internal (staff notes, audit)
and never reaches the patient.

Catalog publishes the vocabulary because it is the dependency root of the modules that
record such changes (Catalog closures, Booking cancellations/reschedules/provider
blocks). The code travels in the PII-free Outbox fact of the change; the worker
composition validates it again before Communications puts it in a notice
``render_context`` as ``patient_reason``.

Codes:

* ``doctor_unavailable`` - the professional cannot attend (generic, no detail);
* ``emergency`` - an emergency at the practice;
* ``illness`` - the professional is ill;
* ``holiday`` - a holiday / day off;
* ``facility_issue`` - a problem with the premises (power, water, repairs);
* ``schedule_change`` - the agenda was reorganized.
"""

from typing import Literal, TypeGuard, get_args

PatientReasonCode = Literal[
    "doctor_unavailable",
    "emergency",
    "illness",
    "holiday",
    "facility_issue",
    "schedule_change",
]

PATIENT_REASON_CODES: frozenset[str] = frozenset(get_args(PatientReasonCode))


def is_patient_reason(value: object) -> TypeGuard[PatientReasonCode]:
    return isinstance(value, str) and value in PATIENT_REASON_CODES
