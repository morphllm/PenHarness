from dataclasses import replace
from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from engagement.auth import (
    AuthenticationError,
    OwnerBindingError,
    VercelOidcVerifier,
    expected_subject,
    require_owner_binding,
)
from engagement.models import AGREEMENT_VERSION, EngagementRequest, EngagementError, make_activity, public_status
from engagement.scope import (
    canonical_hostname,
    public_addresses,
    require_launch_configuration,
    require_model_broker_origin,
    validate_request_scope,
)
from engagement.store import EngagementStore, StoreConflict


# Synthetic account metadata and a run key in Landing's shape; neither is a real credential.
OWNER_USER_ID = "user_synthetic_owner"
RUN_KEY = "sk-" + "SyntheticRunKeyForTestsOnly_0123456789abcdefghijk"[:48]


def request_dict(request_id=None, hostname="app.example.com", inference_key=None,
                 owner_user_id=OWNER_USER_ID):
    request_id = request_id or str(uuid.uuid4())
    body = {
        "id": request_id,
        "target": {"hostname": hostname},
        "authorization": {
            "acceptedAt": datetime.now(timezone.utc).isoformat(),
            "contactEmail": "security@example.com",
            "agreementVersion": AGREEMENT_VERSION,
            "ownerUserId": owner_user_id,
        },
    }
    if inference_key is not None:
        body["inference"] = {"apiKey": inference_key}
    return body


class ModelTests(unittest.TestCase):
    def test_round_trip_and_public_projection(self):
        request = EngagementRequest.from_dict(request_dict())
        durable = request.as_dict()
        self.assertEqual(durable["owner_user_id"], OWNER_USER_ID)
        self.assertEqual(durable["authorization"]["ownerUserId"], OWNER_USER_ID)
        self.assertEqual(EngagementRequest.from_dict(durable), request)
        with tempfile.TemporaryDirectory() as root:
            store = EngagementStore(root)
            accepted = store.create(request)
            self.assertEqual(set(accepted), {"id", "status", "detail"})
            self.assertNotIn("request", accepted)
            self.assertNotIn("pid", accepted)

    def test_rejects_an_unsupported_agreement(self):
        body = request_dict()
        body["authorization"]["agreementVersion"] = "older"
        with self.assertRaises(EngagementError):
            EngagementRequest.from_dict(body)

    def test_rejects_extra_fields_instead_of_forwarding_them(self):
        body = request_dict()
        body["report"] = {"findings": []}
        with self.assertRaises(EngagementError):
            EngagementRequest.from_dict(body)

    def test_strict_target_and_durable_owner_reject_legacy_or_conflicting_fields(self):
        self.assertEqual(EngagementRequest.from_dict(request_dict()).as_dict()["target"],
                         {"hostname": "app.example.com"})
        for value in (str(uuid.uuid4()), "not-a-uuid", 7, None):
            bad = request_dict()
            bad["target"]["verificationId"] = value
            with self.subTest(value=value), self.assertRaises(EngagementError):
                EngagementRequest.from_dict(bad)
        for field, value in (("port", 443), ("verification_id", str(uuid.uuid4()))):
            extra = request_dict()
            extra["target"][field] = value
            with self.subTest(field=field), self.assertRaises(EngagementError):
                EngagementRequest.from_dict(extra)
        durable = request_dict()
        durable["owner_user_id"] = "user_another_synthetic_owner"
        with self.assertRaises(EngagementError):
            EngagementRequest.from_dict(durable)
        durable["legacyOwner"] = durable.pop("owner_user_id")
        with self.assertRaises(EngagementError):
            EngagementRequest.from_dict(durable)

    def test_authorization_requires_exact_complete_payload_shapes(self):
        for field in ("acceptedAt", "contactEmail", "agreementVersion", "ownerUserId"):
            body = request_dict()
            body["authorization"].pop(field)
            with self.subTest(missing=field), self.assertRaises(EngagementError):
                EngagementRequest.from_dict(body)
        for invalid in (None, "", "  ", "*", ["user_one"], "org_synthetic", "admin",
                        "user_one,user_two", " user_synthetic_owner"):
            body = request_dict(owner_user_id=invalid)
            with self.subTest(owner=repr(invalid)), self.assertRaises(EngagementError):
                EngagementRequest.from_dict(body)


class ScopeTests(unittest.TestCase):
    def test_canonical_hostname(self):
        self.assertEqual(canonical_hostname("app.example.com"), "app.example.com")
        self.assertEqual(canonical_hostname("bücher.example"), "xn--bcher-kva.example")
        for target in (
            "https://app.example.com", "127.0.0.1", "[::1]", "localhost",
            "metadata.google.internal", "app.internal", "*.example.com",
            "app.example.com:443", "app.example.com/path", "APP.example.com.",
            "app..example.com", "-bad.example.com", "example",
        ):
            with self.subTest(target=target), self.assertRaises(EngagementError):
                canonical_hostname(target)

    def test_all_resolved_addresses_must_be_public(self):
        self.assertEqual(public_addresses("example.com", resolver=lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))]), {"93.184.216.34"})
        with self.assertRaises(EngagementError):
            public_addresses("example.com", resolver=lambda *a, **k: [
                (2, 1, 6, "", ("93.184.216.34", 443)),
                (2, 1, 6, "", ("10.0.0.4", 443)),
            ])

    def test_launch_fails_closed_without_egress_enforcement(self):
        with self.assertRaises(EngagementError):
            require_launch_configuration({})
        env = {
            "HACK_ME_LAUNCH_ENABLED": "1",
            "HACK_ME_EGRESS_ENFORCED": "1",
            "HACK_ME_EGRESS_PROXY_URL": "http://10.0.0.8:3128",
        }
        self.assertEqual(require_launch_configuration(env), env["HACK_ME_EGRESS_PROXY_URL"])
        env["HACK_ME_EGRESS_PROXY_URL"] = "http://user:password@10.0.0.8:3128"
        with self.assertRaises(EngagementError):
            require_launch_configuration(env)

    def test_private_broker_origin_requires_the_private_endpoint(self):
        origin = "http://morph-penharness-control-preflight.internal:8081"
        self.assertEqual(require_model_broker_origin(origin), origin)
        for invalid in (
            "http://morph-penharness-control-preflight.internal:8080",
            "https://morph-penharness-control-preflight.internal:8081",
            "http://public.example.com:8081",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(EngagementError):
                require_model_broker_origin(invalid)

    def test_activity_is_public_and_counters_are_validated(self):
        activity = make_activity("cves", 26, 7, cve_probes_completed=7, cves_confirmed=1)
        with tempfile.TemporaryDirectory() as root:
            store = EngagementStore(root)
            request = EngagementRequest.from_dict(request_dict())
            store.create(request)
            store.update(request.id, status="running", activity=activity)
            self.assertEqual(store.get(request.id)["activity"], activity)
            self.assertEqual(public_status(store.get(request.id))["activity"], activity)
            with self.assertRaises(EngagementError):
                store.update(request.id, activity=make_activity("cves", 1, 2))



class StoreTests(unittest.TestCase):
    def test_unknown_reads_do_not_create_state(self):
        with tempfile.TemporaryDirectory() as root:
            store = EngagementStore(root)
            unknown = str(uuid.uuid4())
            before = list(Path(root).iterdir())
            with self.assertRaises(KeyError):
                store.get(unknown)
            self.assertEqual(list(Path(root).iterdir()), before)
            self.assertFalse((Path(root) / unknown).exists())

    def test_idempotency_conflict_and_terminal_state(self):
        request = EngagementRequest.from_dict(request_dict())
        with tempfile.TemporaryDirectory() as root:
            store = EngagementStore(root)
            store.create(request)
            self.assertEqual(store.create(request)["status"], "queued")
            other = EngagementRequest.from_dict(request_dict(request.id, "other.example.com"))
            with self.assertRaises(StoreConflict):
                store.create(other)
            store.update(request.id, status="verifying")
            store.update(request.id, status="completed", report={"findings": []})
            with self.assertRaises(StoreConflict):
                store.update(request.id, status="running")
            record = store.get(request.id)
            self.assertFalse("request" in public_status(record))

    def test_owner_is_durable_recoverable_and_part_of_idempotency(self):
        original = EngagementRequest.from_dict(request_dict(inference_key=RUN_KEY))
        changed = EngagementRequest.from_dict(request_dict(
            original.id, inference_key="sk-" + "R" * 48,
            owner_user_id="user_another_synthetic_owner",
        ))
        with tempfile.TemporaryDirectory() as root:
            store = EngagementStore(root)
            store.create(original)
            record = store.get(original.id)
            self.assertEqual(record["request"]["owner_user_id"], OWNER_USER_ID)
            self.assertEqual(record["request"]["authorization"]["ownerUserId"], OWNER_USER_ID)
            recovered = EngagementRequest.from_dict(record["request"])
            self.assertEqual(recovered.owner_user_id, OWNER_USER_ID)
            self.assertEqual(recovered, original)
            with self.assertRaises(StoreConflict):
                store.create(changed)
            self.assertEqual(store.inference_key(original.id), RUN_KEY)
            self.assertNotIn(OWNER_USER_ID, json.dumps(public_status(record)))

    def test_cancel_is_persistent_and_status_is_not_terminal_until_teardown(self):
        request = EngagementRequest.from_dict(request_dict())
        with tempfile.TemporaryDirectory() as root:
            store = EngagementStore(root)
            store.create(request)
            store.request_cancel(request.id)
            self.assertTrue(store.cancel_requested(request.id))
            self.assertEqual(store.get(request.id)["status"], "queued")


class AuthTests(unittest.TestCase):
    def test_owner_binding_supports_each_opaque_authenticated_customer(self):
        for owner in ("user_synthetic_owner", "user_another_synthetic_owner", "user_abc123"):
            request = EngagementRequest.from_dict(request_dict(owner_user_id=owner))
            with self.subTest(owner=owner):
                self.assertEqual(require_owner_binding(request), owner)
        for invalid in (None, "", "   ", "*", "org_synthetic", "admin", "user_one,user_two"):
            body = request_dict(owner_user_id=invalid)
            with self.subTest(owner=repr(invalid)), self.assertRaises(EngagementError):
                EngagementRequest.from_dict(body)
        request = EngagementRequest.from_dict(request_dict())
        malformed = replace(request, owner_user_id="org_not_a_customer_user")
        with self.assertRaises(OwnerBindingError):
            require_owner_binding(malformed)

    def test_owner_is_non_secret_metadata_separate_from_workload_identity(self):
        request = EngagementRequest.from_dict(request_dict())
        self.assertEqual(require_owner_binding(request), OWNER_USER_ID)
        # A structurally valid owner never supplies or replaces OIDC workload authentication.
        with self.assertRaises(AuthenticationError):
            VercelOidcVerifier.from_environment({})

    def test_subject_is_pinned_to_project_and_production(self):
        self.assertEqual(
            expected_subject("morph", "landing", "production"),
            "owner:morph:project:landing:environment:production",
        )
        with self.assertRaises(AuthenticationError):
            expected_subject("morph", "landing", "preview")


    def test_oidc_issuer_hostname_must_be_exact(self):
        with self.assertRaises(AuthenticationError):
            VercelOidcVerifier("https://oidc.vercel.com.evil.example/team", "aud", "sub")

    def test_missing_configuration_fails_closed(self):
        with self.assertRaises(AuthenticationError):
            VercelOidcVerifier.from_environment({})


if __name__ == "__main__":
    unittest.main()
