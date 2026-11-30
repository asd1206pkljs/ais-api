"""job_events.event values (design doc 03 §3.3). Append-only history of a job;
progress is not an event (it lives in jobs.progress)."""

CREATED = "created"
ASSIGNED = "assigned"
ASSIGN_TIMEOUT = "assign_timeout"
STARTED = "started"
CANCEL_REQUESTED = "cancel_requested"
CANCELLED = "cancelled"
COMPLETED = "completed"
FAILED = "failed"
RETRY_SCHEDULED = "retry_scheduled"
SERVER_OFFLINE = "server_offline"
REQUEUED = "requeued"
PRIORITY_CHANGED = "priority_changed"
PINNED = "pinned"
MAX_ATTEMPTS_CHANGED = "max_attempts_changed"
RESULTS_UPLOADED = "results_uploaded"

ALL = frozenset({
    CREATED, ASSIGNED, ASSIGN_TIMEOUT, STARTED, CANCEL_REQUESTED, CANCELLED, COMPLETED, FAILED,
    RETRY_SCHEDULED, SERVER_OFFLINE, REQUEUED, PRIORITY_CHANGED, PINNED, MAX_ATTEMPTS_CHANGED,
    RESULTS_UPLOADED,
})
