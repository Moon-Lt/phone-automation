from __future__ import annotations

import contextvars
import logging


trace_id = contextvars.ContextVar("phone_trace_id", default="-")
log = logging.getLogger("phone_automation")


class PhoneError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False, **details):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = details

    def as_dict(self) -> dict:
        return {"code": self.code, "message": str(self), "retryable": self.retryable,
                "details": self.details}
