from enum import Enum


class JobStatus(str, Enum):
    PENDING = "pending"      # submitted, no server yet
    ASSIGNED = "assigned"    # scheduler picked a server, agent has not started it
    TRAINING = "training"    # running on a server (also used for kind=validate)
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # Legacy "cancel requested" state of the old launcher/web flow. Kept so old
    # rows still load; the new flow never produces it.
    PAUSED = "paused"


# Statuses that occupy a slot on a training server.
RUNNING_STATUSES = (JobStatus.ASSIGNED, JobStatus.TRAINING)
# Statuses from which a job will never move on its own.
TERMINAL_STATUSES = (JobStatus.COMPLETE, JobStatus.FAILED, JobStatus.CANCELLED)
