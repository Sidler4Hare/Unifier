"""Canonical UUID validation for persisted records."""

from unifier import schema


def validate_uuid(value, label: str, *, form: str = "the canonical lowercase UUID form") -> str:
    return schema.check_uuid(value, label, form=form)
