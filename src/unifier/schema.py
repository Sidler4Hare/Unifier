"""Declarative zero-dependency field validation helpers for trust boundaries."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import MISSING, fields as dataclass_fields, replace as dataclass_replace
import math
import os
import re
import uuid

from unifier.errors import ERR_INVALID_RECORD, UnifierError

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


def _raise(error_cls, message: str, code: str | None) -> None:
    if issubclass(error_cls, UnifierError) and code is not None:
        raise error_cls(message, code=code)
    raise error_cls(message)


def require_dict(value, message: str, *, error_cls=UnifierError,
                 code: str | None = ERR_INVALID_RECORD) -> dict:
    """Ensure ``value`` is a dict."""
    if not isinstance(value, dict):
        _raise(error_cls, message, code)
    return value


def require_str(mapping: Mapping, key: str, label: str | None = None, *,
                allow_empty: bool = False, message: str | None = None,
                error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> str:
    """Require ``mapping[key]`` to be a string (non-empty unless ``allow_empty``)."""
    value = mapping.get(key)
    if not isinstance(value, str) or (not allow_empty and not value):
        kind = "string" if allow_empty else "non-empty string"
        _raise(error_cls, message or f"{label or key} must be a {kind}", code)
    return value


def opt_str(mapping: Mapping, key: str, label: str | None = None, *,
            allow_empty: bool = True, allow_none: bool = True,
            message: str | None = None, error_cls=UnifierError,
            code: str | None = ERR_INVALID_RECORD) -> str | None:
    """Validate an optional string field when present (and non-None if ``allow_none``)."""
    if key not in mapping:
        return None
    value = mapping[key]
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or (not allow_empty and not value):
        kind = "string" if allow_empty else "non-empty string"
        _raise(error_cls, message or f"{label or key} must be a {kind}", code)
    return value


def _is_real_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_int(mapping: Mapping, key: str, label: str | None = None, *,
                minimum: int | None = None, maximum: int | None = None,
                message: str | None = None, min_message: str | None = None,
                error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> int:
    """Require ``mapping[key]`` to be an integer (never a bool) within optional bounds."""
    value = mapping.get(key)
    name = label or key
    if not _is_real_int(value):
        _raise(error_cls, message or f"{name} must be an integer", code)
    if minimum is not None and value < minimum:
        _raise(error_cls, min_message or f"{name} must be >= {minimum}", code)
    if maximum is not None and value > maximum:
        _raise(error_cls, min_message or f"{name} must be <= {maximum}", code)
    return value


def opt_int(mapping: Mapping, key: str, label: str | None = None, *,
            minimum: int | None = None, allow_none: bool = True,
            message: str | None = None, min_message: str | None = None,
            error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> int | None:
    """Validate an optional integer field (never a bool)."""
    if key not in mapping:
        return None
    value = mapping[key]
    if value is None and allow_none:
        return None
    return require_int(
        mapping, key, label, minimum=minimum, message=message,
        min_message=min_message, error_cls=error_cls, code=code)


def opt_bool(mapping: Mapping, key: str, label: str | None = None, *,
             allow_none: bool = False, message: str | None = None,
             error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> bool | None:
    """Validate an optional boolean field when present."""
    if key not in mapping:
        return None
    value = mapping[key]
    if value is None and allow_none:
        return None
    if not isinstance(value, bool):
        _raise(error_cls, message or f"{label or key} must be a boolean", code)
    return value


def check_choice(value, allowed: Collection[str], label: str, *,
                 type_message: str | None = None,
                 unknown_message: str | None = None,
                 error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> str:
    """Validate that ``value`` is a string belonging to ``allowed``."""
    if not isinstance(value, str):
        _raise(error_cls, type_message or f"{label} must be a string", code)
    if value not in allowed:
        _raise(error_cls, unknown_message or f"unknown {label}: {value!r}", code)
    return value


def require_choice(mapping: Mapping, key: str, allowed: Collection[str],
                   label: str | None = None, *, type_message: str | None = None,
                   unknown_message: str | None = None,
                   error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> str:
    """Require ``mapping[key]`` to be a string in ``allowed``."""
    return check_choice(
        mapping.get(key), allowed, label or key,
        type_message=type_message, unknown_message=unknown_message,
        error_cls=error_cls, code=code)


def opt_choice(mapping: Mapping, key: str, allowed: Collection[str],
               label: str | None = None, *, allow_none: bool = False,
               type_message: str | None = None,
               unknown_message: str | None = None,
               error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> str | None:
    """Validate an optional string choice field when present."""
    if key not in mapping:
        return None
    value = mapping[key]
    if value is None and allow_none:
        return None
    return check_choice(
        value, allowed, label or key,
        type_message=type_message, unknown_message=unknown_message,
        error_cls=error_cls, code=code)


def require_sha256(value, message: str, *, prefix: str = "",
                   error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> str:
    """Validate a lowercase 64-hex SHA-256 string with optional fixed prefix."""
    if not isinstance(value, str) or not value.startswith(prefix):
        _raise(error_cls, message, code)
    hex_part = value[len(prefix):]
    if not _SHA256_RE.fullmatch(hex_part):
        _raise(error_cls, message, code)
    return value


def require_abs_path(value, message: str, *, normalized: bool = False,
                     norm_message: str | None = None,
                     error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> str:
    """Validate an absolute path string free of NUL and newline characters."""
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value or "\n" in value:
        _raise(error_cls, message, code)
    if normalized and os.path.normpath(value) != value:
        _raise(error_cls, norm_message or message, code)
    return value


def require_str_list(mapping: Mapping, key: str, message: str, *,
                     allow_empty_list: bool = True, allow_empty_item: bool = True,
                     item_message: str | None = None,
                     error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> list[str]:
    """Require ``mapping[key]`` to be a list of strings."""
    value = mapping.get(key)
    if not isinstance(value, list) or (not allow_empty_list and not value):
        _raise(error_cls, message, code)
    for item in value:
        if not isinstance(item, str) or (not allow_empty_item and not item):
            _raise(error_cls, item_message or message, code)
    return value


def check_schema_version(value, *, max_version: int, min_version: int = 1,
                         label: str = "record", exact: bool = False,
                         type_message: str | None = None,
                         range_message: str | None = None,
                         error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> int:
    """Validate a persisted schema_version integer (never a bool)."""
    if not _is_real_int(value):
        _raise(error_cls, type_message or f"{label} schema_version must be an integer", code)
    if exact and value != max_version:
        _raise(error_cls, range_message or f"{label} schema_version {value!r} is not supported", code)
    if value < min_version or value > max_version:
        _raise(error_cls, range_message or f"{label} schema_version {value!r} is not supported", code)
    return value


def check_uuid(value, label: str, *, form: str = "the canonical lowercase UUID form",
               not_str_message: str | None = None, invalid_message: str | None = None,
               form_message: str | None = None,
               error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> str:
    """Validate a canonical lowercase UUID string."""
    if not isinstance(value, str):
        _raise(error_cls, not_str_message or f"{label} must be a string", code)
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as exc:
        msg = invalid_message or f"{label} is not a UUID: {value!r}"
        if issubclass(error_cls, UnifierError) and code is not None:
            raise error_cls(msg, code=code) from exc
        raise error_cls(msg) from exc
    if str(parsed) != value:
        _raise(error_cls, form_message or f"{label} must be {form}", code)
    return value


def require_uuid(mapping: Mapping, key: str, label: str | None = None, **kwargs) -> str:
    """Require ``mapping[key]`` to be a canonical lowercase UUID string."""
    return check_uuid(mapping.get(key), label or key, **kwargs)


def opt_uuid(mapping: Mapping, key: str, label: str | None = None, *,
             allow_none: bool = True, **kwargs) -> str | None:
    """Validate an optional canonical lowercase UUID field when present."""
    if key not in mapping:
        return None
    value = mapping[key]
    if value is None and allow_none:
        return None
    return check_uuid(value, label or key, **kwargs)


def require_bool(mapping: Mapping, key: str, label: str | None = None, *,
                 message: str | None = None,
                 error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> bool:
    """Require ``mapping[key]`` to be a boolean."""
    value = mapping.get(key)
    if not isinstance(value, bool):
        _raise(error_cls, message or f"{label or key} must be a boolean", code)
    return value


def _is_real_number(value) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value))


def require_number(mapping: Mapping, key: str, label: str | None = None, *,
                   message: str | None = None,
                   error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> int | float:
    """Require ``mapping[key]`` to be a finite int or float (never a bool)."""
    value = mapping.get(key)
    if not _is_real_number(value):
        _raise(error_cls, message or f"{label or key} must be a number", code)
    return value


def opt_number(mapping: Mapping, key: str, label: str | None = None, *,
               allow_none: bool = True, message: str | None = None,
               error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> int | float | None:
    """Validate an optional finite number field (never a bool)."""
    if key not in mapping:
        return None
    value = mapping[key]
    if value is None and allow_none:
        return None
    if not _is_real_number(value):
        _raise(error_cls, message or f"{label or key} must be a number or null", code)
    return value


def require_relative_parts(value, label: str, *,
                           error_cls=UnifierError, code: str | None = ERR_INVALID_RECORD) -> list[str]:
    """Validate a safe relative POSIX path and return its non-empty path components."""
    if not isinstance(value, str) or not value:
        _raise(error_cls, f"{label} must be a non-empty string", code)
    if value.startswith("/"):
        _raise(error_cls, f"{label} must not be absolute", code)
    if "\x00" in value or "\n" in value:
        _raise(error_cls, f"{label} contains an invalid character", code)
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        _raise(error_cls, f"{label} must not contain empty, '.' or '..' components", code)
    return parts


def bind_options(cls, func_name: str, options, kwargs: dict):
    """Merge an optional frozen options dataclass with trailing keyword arguments."""
    fields = dataclass_fields(cls)
    allowed = {item.name for item in fields}
    unknown = next((key for key in kwargs if key not in allowed), None)
    if unknown is not None:
        raise TypeError(f"{func_name}() got an unexpected keyword argument {unknown!r}")
    if options is not None:
        if not isinstance(options, cls):
            raise TypeError(f"{func_name}() options must be {cls.__name__}")
        return dataclass_replace(options, **kwargs) if kwargs else options
    missing = next(
        (item.name for item in fields
         if item.default is MISSING and item.default_factory is MISSING and item.name not in kwargs),
        None,
    )
    if missing is not None:
        raise TypeError(f"{func_name}() missing required keyword-only argument: {missing!r}")
    return cls(**kwargs)
