from typing import Generic, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class PaginationMeta(BaseModel):
    total: int
    page: int
    limit: int
    pages: int


class FieldError(BaseModel):
    """One validation problem: `field` is a path such as `modules[3].cluster`."""

    field: str
    message: str


class APIResponse(BaseModel, Generic[T]):
    success: bool
    data: T | None = None
    error: str | None = None
    # Structured validation problems (422 only); `error` keeps the summary.
    errors: list[FieldError] | None = None
    metadata: PaginationMeta | None = None

    @classmethod
    def ok(cls, data: T, metadata: PaginationMeta | None = None) -> "APIResponse[T]":
        return cls(success=True, data=data, metadata=metadata)

    @classmethod
    def fail(cls, error: str, errors: list[dict] | None = None) -> "APIResponse[None]":
        return cls(success=False, data=None, error=error,
                   errors=[FieldError(**e) for e in errors] if errors else None)
