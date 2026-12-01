"""Errors the lifecycle CLI can report without a traceback."""

ERR_INVALID_RECORD = "INVALID_RECORD"
ERR_INVALID_ARGUMENT = "INVALID_ARGUMENT"
ERR_BINDING_MISMATCH = "BINDING_MISMATCH"
ERR_ENV_NOT_FOUND = "ENV_NOT_FOUND"
ERR_LOCK_BUSY = "LOCK_BUSY"
ERR_POLICY_REFUSED = "POLICY_REFUSED"
ERR_RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
ERR_RUNTIME_UNAVAILABLE = "RUNTIME_UNAVAILABLE"
ERR_PACKAGE_FAILED = "PACKAGE_FAILED"


class UnifierError(RuntimeError):
    """Domain error with an optional stable machine code and next-step hint."""

    def __init__(self, message: str = "", *, code: str | None = None, hint: str | None = None):
        super().__init__(message)
        if code is not None or not hasattr(self, "code"):
            self.code = code
        if hint is not None or not hasattr(self, "hint"):
            self.hint = hint


# Old import name. Callers and the compatibility package can still use it.
MultilinuxError = UnifierError
