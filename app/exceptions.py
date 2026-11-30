class NotFoundError(Exception):
    def __init__(self, resource: str, resource_id: str | int):
        self.resource = resource
        self.resource_id = resource_id
        super().__init__(f"{resource} with id '{resource_id}' not found")


class AuthenticationError(Exception):
    def __init__(self, message: str = "Authentication failed"):
        super().__init__(message)


class AuthorizationError(Exception):
    def __init__(self, message: str = "Insufficient permissions"):
        super().__init__(message)


class ConflictError(Exception):
    def __init__(self, message: str):
        super().__init__(message)


class ValidationError(Exception):
    """422. `errors` carries the structured per-field list of design doc 02 §2:
    [{"field": "<path>", "message": "<text>"}, ...]; `message` is the summary."""

    def __init__(self, message: str, errors: list[dict] | None = None):
        self.errors: list[dict] = list(errors or [])
        super().__init__(message)


class PayloadTooLargeError(Exception):
    """413: request body over the limit for its endpoint."""

    def __init__(self, message: str = "Request body too large"):
        super().__init__(message)


class InsufficientCreditsError(Exception):
    def __init__(self, message: str = "크레딧이 부족합니다. 관리자에게 문의하세요."):
        super().__init__(message)


class EmailNotVerifiedError(Exception):
    def __init__(self, message: str = "Email not verified"):
        super().__init__(message)


class AccountPendingApprovalError(Exception):
    def __init__(self, message: str = "Account awaiting approval"):
        super().__init__(message)


class AccountDisabledError(Exception):
    def __init__(self, message: str = "Account disabled"):
        super().__init__(message)


class AccountLockedError(Exception):
    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        minutes = -(-self.retry_after_seconds // 60)  # ceil
        super().__init__(
            f"Too many failed login attempts. Try again in {minutes} minute(s) "
            "or reset your password."
        )
