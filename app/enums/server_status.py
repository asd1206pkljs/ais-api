from enum import Enum


class ServerStatus(str, Enum):
    ACTIVE = "active"
    # Disabled servers keep their key but are excluded from assignment.
    DISABLED = "disabled"
