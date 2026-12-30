from base64 import b64encode, urlsafe_b64decode
from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

from community_base.jobs.registry import JobContext
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.utils import timezone

from accounts.erasure_jobs import expire_erasure_downloads
from accounts.models import ErasureDownload
from accounts.privacy_capabilities import ERASURE_DELIVERY, ERASURE_PERMISSION
from accounts.services.erasure_download import store_chunk
from management_auth.models import APIPrincipal
from management_auth.services import create_principal, issue_credential_once

PUBLIC = "/privacy/export/"
OPERATOR = "/api/v1/admin/privacy/erasure/delivery"
DATA = b'{"fixture": "synthetic-only"}\n'


class ErasureDownloadTests(TestCase):
    def setUp(self):
        self.token = token_urlsafe(32)
        self.digest = sha256(self.token.encode()).hexdigest()
        self.case_id = uuid4()
        self.expiry = timezone.now() + timedelta(days=7)
        nonce = b"fixture-test"
        self.envelope = nonce + AESGCM(urlsafe_b64decode(self.token + "=")).encrypt(
            nonce, DATA, str(self.case_id).encode("ascii")
        )
        self.browser = Client(enforce_csrf_checks=True)

    def store_fixture(self):
        return store_chunk(
            self.case_id,
            self.digest,
            self.expiry,
            self.envelope,
            offset=0,
            sealed_size=len(self.envelope),
            file_digest=sha256(self.envelope).hexdigest(),
        )

    def test_prefetch_and_metadata_do_not_download_or_require_an_account(self):
        case = self.store_fixture()
        landing = self.browser.get(PUBLIC)
        self.assertContains(landing, "Download")
        self.assertNotContains(landing, self.token)
        self.assertIn("no-store", landing.headers["Cache-Control"])
        self.assertEqual(landing.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(self.browser.get(PUBLIC + "file").status_code, 405)
        self.assertEqual(self.browser.get(PUBLIC + "restore").status_code, 405)
        metadata = self.browser.post(PUBLIC + "check", {"token": self.token})
        self.assertEqual(
            metadata.json(),
            {
                "name": "your-data.json",
                "size": len(DATA),
                "restore_requested": False,
            },
        )
        self.assertFalse(case.downloads.exists())

    def test_downloads_return_exact_bytes_and_each_is_recorded(self):
        case = self.store_fixture()
        started = timezone.now()
        for _ in range(2):
            response = self.browser.post(PUBLIC + "file", {"token": self.token})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, DATA)
            self.assertEqual(
                response.headers["Content-Disposition"], 'attachment; filename="your-data.json"'
            )
        events = list(case.downloads.values_list("downloaded_at", flat=True))
        self.assertEqual(len(events), 2)
        self.assertTrue(all(started <= event <= timezone.now() for event in events))

    def test_restore_requests_are_idempotent_and_logged_on_the_same_case(self):
        case = self.store_fixture()
        response = self.browser.post(PUBLIC + "restore", {"token": self.token})
        self.assertTrue(response.json()["restore_requested"])
        case.refresh_from_db()
        at = case.restore_requested_at
        self.assertIsNotNone(at)
        self.browser.post(PUBLIC + "restore", {"token": self.token})
        case.refresh_from_db()
        self.assertEqual(case.restore_requested_at, at)

    def test_unknown_and_expired_credentials_get_the_same_empty_page(self):
        case = self.store_fixture()
        ErasureDownload.objects.filter(pk=self.case_id).update(expires_at=timezone.now())
        for operation in ("check", "file", "restore"):
            expired = self.browser.post(PUBLIC + operation, {"token": self.token})
            unknown = self.browser.post(PUBLIC + operation, {"token": token_urlsafe(32)})
            self.assertEqual(expired.content, unknown.content)
            self.assertContains(expired, "Download link expired", status_code=410)
            self.assertNotContains(expired, "your-data.json", status_code=410)
            self.assertNotContains(expired, str(self.case_id), status_code=410)
            self.assertNotIn("Content-Disposition", expired.headers)
        self.assertFalse(case.downloads.exists())
        self.assertIsNone(case.restore_requested_at)
        expire_erasure_downloads(JobContext(uuid4(), None, 1, "test-worker", uuid4()), {})
        case.refresh_from_db()
        self.assertIsNone(case.sealed_file)
        self.assertIsNone(case.token_digest)
        self.assertIsNotNone(case.deleted_at)

    def test_operator_endpoint_checks_scope_and_purges_file_and_token_in_one_step(self):
        payload = {
            "case_id": str(self.case_id),
            "operation": "store",
            "token_digest": self.digest,
            "expires_at": self.expiry.isoformat(),
            "sealed_file": b64encode(self.envelope).decode(),
            "offset": 0,
            "sealed_size": len(self.envelope),
            "file_digest": sha256(self.envelope).hexdigest(),
        }
        self.assertEqual(
            self.client.post(OPERATOR, payload, content_type="application/json").status_code, 401
        )
        permission = Permission.objects.get(
            content_type__app_label="accounts", codename="erase_website_records"
        )
        principal = create_principal(
            kind=APIPrincipal.Kind.SERVICE,
            name="test-delivery-operator",
            identity_snapshot="service:test-delivery-operator",
            permissions=(permission,),
        )
        result = issue_credential_once(
            actor_principal=principal,
            target_principal_id=principal.id,
            name=principal.name,
            scopes=(ERASURE_DELIVERY,),
            idempotency_key="test-delivery",
            actor_permission=ERASURE_PERMISSION,
        )
        headers = {"Authorization": f"Bearer {result.response['token']}"}

        def operator(body):
            return self.client.post(
                OPERATOR, body, content_type="application/json", headers=headers
            )

        prefix = {**payload, "sealed_file": b64encode(self.envelope[:12]).decode()}
        response = operator(prefix)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["ready"])
        self.assertEqual(self.browser.post(PUBLIC + "file", {"token": self.token}).status_code, 410)
        self.assertEqual(operator(prefix).json(), response.json())
        suffix = {**payload, "offset": 12, "sealed_file": b64encode(self.envelope[12:]).decode()}
        response = operator(suffix)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ready"])
        self.assertEqual(response.json()["file_digest"], sha256(self.envelope).hexdigest())
        self.assertEqual(operator(suffix).json(), response.json())
        self.assertEqual(operator({**payload, "token_digest": "0" * 64}).status_code, 409)
        self.assertNotEqual(ErasureDownload.objects.get(pk=self.case_id).sealed_file, DATA)
        self.assertEqual(self.browser.post(PUBLIC + "file", {"token": self.token}).content, DATA)
        expire = {"operation": "expire", "case_id": str(self.case_id)}
        self.assertIsNone(operator(expire).json()["deleted_at"])
        ErasureDownload.objects.filter(pk=self.case_id).update(expires_at=timezone.now())
        record = operator(expire).json()
        self.assertIsNotNone(record["deleted_at"])
        self.assertEqual(operator(expire).json(), record)
        case = ErasureDownload.objects.get(pk=self.case_id)
        self.assertIsNone(case.sealed_file)
        self.assertIsNone(case.token_digest)
