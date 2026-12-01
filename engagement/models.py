"""Strict request/response models for paid engagements."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import re
import uuid

AGREEMENT_VERSION = "2026-11-26-v1"  # landing src/lib/hack-me.ts HACK_ME_AGREEMENT_VERSION
STATUSES = {
    "verifying",
    "queued",
    "provisioning",
    "running",
    "harvesting",
    "completed",
    "failed",
    "cancelled",
}
ACTIVE_STATUSES = {"verifying", "queued", "provisioning", "running", "harvesting"}
ACTIVITY_PHASES = {"surface", "stack", "cves", "logic", "chains", "completed"}
_ACTIVITY_KEYS = {
    "phase", "tasksPlanned", "tasksCompleted", "cveProbesCompleted", "cvesConfirmed",
    "chainsCompleted", "chainsConfirmed",
}


def make_activity(phase, tasks_planned, tasks_completed, cve_probes_completed=0,
                  cves_confirmed=0, chains_completed=0, chains_confirmed=0):
    return {
        "phase": phase,
        "tasksPlanned": tasks_planned,
        "tasksCompleted": tasks_completed,
        "cveProbesCompleted": cve_probes_completed,
        "cvesConfirmed": cves_confirmed,
        "chainsCompleted": chains_completed,
        "chainsConfirmed": chains_confirmed,
    }


def public_activity(value):
    if not isinstance(value, dict) or set(value) != _ACTIVITY_KEYS:
        raise EngagementError("engagement has malformed activity")
    if value["phase"] not in ACTIVITY_PHASES:
        raise EngagementError("engagement activity has an unknown phase")
    for key in _ACTIVITY_KEYS - {"phase"}:
        number = value[key]
        if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= 1_000_000:
            raise EngagementError("engagement activity has an invalid counter")
    if value["tasksCompleted"] > value["tasksPlanned"]:
        raise EngagementError("engagement activity completes more tasks than it planned")
    return dict(value)


_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_CLERK_USER_ID = re.compile(r"user_[A-Za-z0-9_-]+")
# A Morph API key as Landing mints it: `sk-` + nanoid(48) (URL-safe alphabet), 51 characters.
_INFERENCE_API_KEY = re.compile(r"sk-[A-Za-z0-9_-]{48}")


class EngagementError(ValueError):
    """A safe, actionable error that may be returned to the caller."""


def _required_string(value: object, name: str, limit: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise EngagementError(f"{name} must be a non-empty string of at most {limit} characters")
    return value.strip()


def engagement_id(value: object) -> str:
    try:
        parsed = uuid.UUID(_required_string(value, "id", 36))
    except (ValueError, AttributeError) as exc:
        raise EngagementError("id must be a UUID") from exc
    return str(parsed)


def inference_api_key(value: object) -> str:
    """The run's Morph API key. Errors never echo the value."""
    if not isinstance(value, str) or not _INFERENCE_API_KEY.fullmatch(value):
        raise EngagementError("inference.apiKey must be a Morph API key")
    return value


def clerk_user_id(value: object, name: str = "authorization.ownerUserId") -> str:
    """One exact Clerk user identifier; never a list, wildcard, org, or role."""
    if (not isinstance(value, str) or value != value.strip() or len(value) > 255
            or not _CLERK_USER_ID.fullmatch(value)):
        raise EngagementError(f"{name} must be exactly one Clerk user ID")
    return value


@dataclass(frozen=True)
class EngagementRequest:
    id: str
    hostname: str
    accepted_at: str
    contact_email: str
    agreement_version: str
    # Non-secret identity metadata binding this assessment to Landing's authenticated account.
    owner_user_id: str
    # The run's own Morph API key, minted by Landing per paid engagement. It is a credential,
    # not part of the request's identity: never in repr, equality, as_dict() or record.json.
    # The store keeps it in its own 0600 file, and a retried POST may rotate it.
    inference_api_key: str | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_dict(cls, value: object) -> "EngagementRequest":
        required = {"id", "target", "authorization"}
        optional = {"inference", "owner_user_id"}
        if (not isinstance(value, dict) or not required <= set(value)
                or set(value) - required - optional):
            raise EngagementError(
                "body must contain id, target, and authorization, with only inference and the "
                "durable owner_user_id as optional fields"
            )
        api_key = None
        if "inference" in value:
            inference = value["inference"]
            if not isinstance(inference, dict) or set(inference) != {"apiKey"}:
                raise EngagementError("inference must contain exactly apiKey")
            api_key = inference_api_key(inference["apiKey"])
        target = value["target"]
        authorization = value["authorization"]
        if not isinstance(target, dict) or set(target) != {"hostname"}:
            raise EngagementError("target must contain exactly hostname")
        if not isinstance(authorization, dict) or set(authorization) != {
            "acceptedAt",
            "contactEmail",
            "agreementVersion",
            "ownerUserId",
        }:
            raise EngagementError(
                "authorization must contain exactly acceptedAt, contactEmail, agreementVersion, "
                "and ownerUserId"
            )

        request_id = engagement_id(value["id"])
        owner_user_id = clerk_user_id(authorization["ownerUserId"])
        if "owner_user_id" in value:
            durable_owner = clerk_user_id(value["owner_user_id"], "owner_user_id")
            if durable_owner != owner_user_id:
                raise EngagementError("owner_user_id must match authorization.ownerUserId")
        hostname = _required_string(target["hostname"], "target.hostname", 253)
        accepted_at = _required_string(authorization["acceptedAt"], "authorization.acceptedAt", 40)
        try:
            parsed_date = datetime.fromisoformat(accepted_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise EngagementError("authorization.acceptedAt must be an ISO-8601 timestamp") from exc
        if parsed_date.tzinfo is None:
            raise EngagementError("authorization.acceptedAt must include a timezone")
        contact_email = _required_string(authorization["contactEmail"], "authorization.contactEmail", 254)
        if not _EMAIL.fullmatch(contact_email):
            raise EngagementError("authorization.contactEmail must be an email address")
        agreement_version = _required_string(
            authorization["agreementVersion"], "authorization.agreementVersion", 40
        )
        if agreement_version != AGREEMENT_VERSION:
            raise EngagementError("authorization.agreementVersion is not supported")
        return cls(
            id=request_id,
            hostname=hostname,
            accepted_at=accepted_at,
            contact_email=contact_email,
            agreement_version=agreement_version,
            owner_user_id=owner_user_id,
            inference_api_key=api_key,
        )

    def as_dict(self) -> dict:
        """The durable request, compared on a retried POST. Never includes the inference key."""
        return {
            "id": self.id,
            "target": {"hostname": self.hostname},
            "authorization": {
                "acceptedAt": self.accepted_at,
                "contactEmail": self.contact_email,
                "agreementVersion": self.agreement_version,
                "ownerUserId": self.owner_user_id,
            },
            "owner_user_id": self.owner_user_id,
        }


def public_status(record: dict) -> dict:
    """Project durable state onto the only fields landing may read."""
    status = record.get("status")
    if status not in STATUSES:
        raise EngagementError("engagement has an invalid status")
    result = {"id": engagement_id(record.get("id")), "status": status}
    if record.get("detail"):
        result["detail"] = _required_string(record["detail"], "detail", 500)
    if record.get("report") is not None:
        result["report"] = record["report"]
    if record.get("activity") is not None:
        result["activity"] = public_activity(record["activity"])
    return result
