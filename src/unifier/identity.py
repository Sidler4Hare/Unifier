"""Versioned environment identity and conservative launch bindings.

The user-visible environment id is an alias. The durable identity is the pair
``environment_uuid`` + positive ``generation``. New records start at schema 2
and generation 1. Schema 1 records without identity stay readable and can be
migrated explicitly; nothing here writes to a record on its own.
"""

from dataclasses import dataclass
import uuid

from unifier.errors import UnifierError
from unifier.record_ids import validate_uuid
from unifier.schema import (
    check_schema_version,
    opt_bool,
    opt_choice,
    require_abs_path,
    require_dict,
    require_int,
    require_sha256,
    require_str,
    require_str_list,
)
from unifier.share_label import effective_policy as effective_share_label_policy


CURRENT_SCHEMA_VERSION = 2
# Schema 1 records predate identity. Future schemas are refused rather than
# guessed at, because they may have a different identity meaning.
_BINDING_FIELDS = (
    "environment_id",
    "environment_uuid",
    "generation",
    "container_id",
)


@dataclass(frozen=True)
class EnvironmentBinding:
    """Validated identity binding shared by environments, launches, and views."""

    environment_id: str
    environment_uuid: str
    generation: int
    container_id: str

    def to_dict(self) -> dict:
        return {
            "environment_id": self.environment_id,
            "environment_uuid": self.environment_uuid,
            "generation": self.generation,
            "container_id": self.container_id,
        }

    @classmethod
    def from_dict(cls, raw) -> "EnvironmentBinding":
        checked = validate_binding(raw)
        return cls(
            environment_id=checked["environment_id"],
            environment_uuid=checked["environment_uuid"],
            generation=checked["generation"],
            container_id=checked["container_id"],
        )


def schema_version(record: dict) -> int:
    """Return a supported record schema, refusing unknown/future versions."""
    value = record.get("schema_version", 1)
    range_msg = (
        f"environment schema_version {value} is invalid"
        if isinstance(value, int) and not isinstance(value, bool) and value < 1
        else f"environment schema_version {value} is newer than this build "
             f"supports ({CURRENT_SCHEMA_VERSION}); refusing to migrate or modify it"
    )
    return check_schema_version(
        value,
        max_version=CURRENT_SCHEMA_VERSION,
        label="environment",
        type_message="environment schema_version must be an integer",
        range_message=range_msg,
    )


def canonical_uuid(value) -> str:
    return validate_uuid(value, "environment_uuid")


def identity(record: dict, *, required: bool = False):
    """Return ``(environment_uuid, generation)`` or None.

    A half-written identity is an error, never a reason to issue a new UUID.
    """
    has_uuid = "environment_uuid" in record
    has_generation = "generation" in record
    if not has_uuid and not has_generation:
        if required:
            raise UnifierError(
                "environment has no versioned identity; run 'env migrate' explicitly")
        return None
    missing = [k for k, present in (("environment_uuid", has_uuid), ("generation", has_generation))
               if not present]
    if missing:
        raise UnifierError(
            "environment identity is incomplete: missing "
            + ", ".join(missing) + "; refusing to issue a new identity")
    nulls = [k for k in ("environment_uuid", "generation") if record[k] is None]
    if nulls:
        raise UnifierError(
            "environment identity is malformed: null value for " + ", ".join(nulls))
    environment_uuid = canonical_uuid(record["environment_uuid"])
    generation = require_int(
        record, "generation", "environment generation",
        minimum=1,
        message="environment generation must be a positive integer",
        min_message="environment generation must be a positive integer",
    )
    return environment_uuid, generation


def stamp_new_identity(record: dict) -> dict:
    """Add a fresh identity to an otherwise validated new record."""
    record["environment_uuid"] = str(uuid.uuid4())
    record["generation"] = 1
    record["schema_version"] = CURRENT_SCHEMA_VERSION
    return record


def check_record_header(record: dict, env_id: str) -> None:
    """Checks shared by migration and launch binding."""
    require_dict(record, "environment record must be a JSON object")
    if record.get("id") != env_id:
        raise UnifierError(
            f"environment record {env_id} has mismatched id {record.get('id')!r}")
    schema_version(record)


def _validate_migratable_runtime(record: dict) -> None:
    runtime = require_dict(record.get("runtime"), "legacy environment runtime must be an object")
    for key in ("container_id", "container_name", "project"):
        require_str(runtime, key, message=f"legacy environment field {key} must be a non-empty string")
    if runtime.get("backend") != "podman":
        raise UnifierError("legacy environment runtime.backend must be podman")
    if runtime["container_id"] != record["writable_revision"]:
        raise UnifierError(
            "legacy environment writable_revision does not match runtime.container_id")
    for key, allowed in (
        ("network", {"none", "pasta"}),
        ("selinux_label", {"default", "disable"}),
        ("user_namespace", {"rootless-default", "keep-id"}),
        ("ipc", {"private", "host"}),
    ):
        opt_choice(
            runtime, key, allowed,
            type_message=f"legacy environment runtime.{key} must be a string",
            unknown_message=f"legacy environment runtime.{key} is invalid",
        )
    if "devices" in runtime:
        require_str_list(runtime, "devices", "legacy environment runtime.devices must be a list of strings")
    for key in ("rootless", "full_init"):
        opt_bool(runtime, key, message=f"legacy environment runtime.{key} must be a boolean")


def _validate_migratable_shares(record: dict) -> None:
    shares = record.get("shared_mounts")
    if not isinstance(shares, list):
        raise UnifierError("legacy environment shared_mounts must be a list")
    for share in shares:
        require_dict(share, "legacy environment shared_mounts entries must be objects")
        for key in ("host", "container", "options"):
            require_str(
                share, key, allow_empty=True,
                message=f"legacy environment shared_mounts entry {key} must be a string",
            )
        if not share["host"].startswith("/") or not share["container"].startswith("/"):
            raise UnifierError("legacy environment shared_mounts paths must be absolute")


def _validate_migratable_optional(record: dict) -> None:
    if record.get("desktop") is not None:
        desktop = require_dict(record["desktop"], "legacy environment desktop must be an object or null")
        require_dict(desktop.get("env"), "legacy environment desktop.env must be an object")
        if not isinstance(desktop.get("mounts"), list):
            raise UnifierError("legacy environment desktop.mounts must be a list")
    if record.get("arch") is not None:
        require_dict(record["arch"], "legacy environment arch must be an object or null")
    if "scope" in record:
        require_str(record, "scope", allow_empty=True, message="legacy environment scope must be a string")


def validate_migratable_record(record: dict, env_id: str) -> None:
    """Validate the whole legacy record before giving it a durable identity."""
    check_record_header(record, env_id)
    for key in ("target", "distribution_id", "version_track", "update_policy",
                "architecture", "writable_revision", "runtime_state",
                "package_inventory_sha256", "package_inventory_path",
                "created_at", "updated_at"):
        require_str(record, key, message=f"legacy environment field {key} must be a non-empty string")
    for key, minimum in (("content_revision", 1), ("package_inventory_count", 1),
                         ("created_by_uid", 0), ("created_by_gid", 0)):
        require_int(
            record, key, minimum=minimum,
            message=f"legacy environment field {key} must be an integer",
            min_message=f"legacy environment field {key} must be >= {minimum}",
        )
    require_sha256(
        record["package_inventory_sha256"],
        "legacy environment package_inventory_sha256 must be 64 lowercase hex digits",
    )

    base_image = require_dict(record.get("base_image"), "legacy environment base_image must be an object")
    require_str(base_image, "source", message="legacy environment field source must be a non-empty string")
    digest = require_str(
        base_image, "manifest_digest",
        message="legacy environment field manifest_digest must be a non-empty string",
    )
    require_sha256(
        digest, "legacy environment base_image.manifest_digest must be sha256:<64 hex>",
        prefix="sha256:",
    )
    reference = require_str(
        base_image, "locked_reference",
        message="legacy environment field locked_reference must be a non-empty string",
    )
    if not reference.endswith("@" + digest):
        raise UnifierError(
            "legacy environment base_image.locked_reference does not pin manifest_digest")

    _validate_migratable_runtime(record)
    _validate_migratable_shares(record)

    observed = require_dict(record.get("observed"), "legacy environment observed must be an object")
    for key in ("kernel", "machine", "os_release_id"):
        require_str(observed, key, message=f"legacy environment field {key} must be a non-empty string")
    if observed["machine"] != "x86_64":
        raise UnifierError("legacy environment observed.machine must be x86_64")

    effective_share_label_policy(record)
    _validate_migratable_optional(record)


def binding_for(record: dict) -> dict:
    """Pin the current environment instance for a new launch record."""
    environment_uuid, generation = identity(record, required=True)
    runtime = require_dict(record.get("runtime"), "environment runtime record is missing")
    container_id = require_str(
        runtime, "container_id",
        message="environment has no container_id; cannot bind an application",
    )
    return {
        "environment_id": record["id"],
        "environment_uuid": environment_uuid,
        "generation": generation,
        "container_id": container_id,
    }


def validate_binding(binding) -> dict:
    """Validate the shape of a stored launch binding without consulting a record."""
    require_dict(binding, "launch record has no versioned environment binding")
    missing = [key for key in _BINDING_FIELDS if binding.get(key) in (None, "")]
    if missing:
        raise UnifierError(
            "launch environment binding is incomplete: " + ", ".join(missing))
    require_str(binding, "environment_id", allow_empty=True,
                message="launch binding environment_id must be a string")
    canonical_uuid(binding["environment_uuid"])
    require_int(
        binding, "generation", minimum=1,
        message="launch binding generation must be a positive integer",
        min_message="launch binding generation must be a positive integer",
    )
    require_str(binding, "container_id", allow_empty=True,
                message="launch binding container_id must be a string")
    return binding
