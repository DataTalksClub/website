"""LinkedIn app share links (``https://lnkd.in/p/<token>``) on the evidence form.

All data is synthetic: the token, the post slug and every address. The TLS
tests talk to a throwaway server on loopback; nothing leaves the machine.
"""

import datetime
import os
import socket
import ssl
import tempfile
import threading
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from django.test import SimpleTestCase
from django.urls import reverse

from accounts.studio_test_support import authenticated_studio_client
from slack_access import linkedin_short_links as short
from slack_access import services
from slack_access.forms import LinkedInEvidenceForm
from slack_access.models import Application, Decision, LinkedInEvidence
from slack_access.tests.test_linkedin import POST, Base

#: The reported shape: an 8-character token under /p/ on lnkd.in (synthetic token).
SHORT = "https://lnkd.in/p/Ab3dEf9h"
CANONICAL = (
    "https://www.linkedin.com/posts/synthetic-person_im-applying-to-join-the-"
    "datatalksclub-slack-share-7100000000000000000-abcd/"
)
LOCATION = CANONICAL + "?utm_source=share&utm_medium=member_android&rcm=SYNTHETIC#x"


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _authority():
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("Synthetic test CA"))
        .issuer_name(_name("Synthetic test CA"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _leaf(ca_key, ca_cert, hostname):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(hostname))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


class _Server:
    """A one-shot HTTPS server on loopback that records each request line it gets."""

    def __init__(self, directory, cert, key, *, status=301, location=LOCATION):
        self.connections = 0
        self.requests = []
        cert_path = os.path.join(directory, "leaf.pem")
        with open(cert_path, "wb") as handle:
            handle.write(cert.public_bytes(serialization.Encoding.PEM))
            handle.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert_path)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.2)
        self.stopped = threading.Event()
        self.port = self.listener.getsockname()[1]
        self.status, self.location = status, location
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stopped.is_set():
            try:
                raw, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            try:
                with self.context.wrap_socket(raw, server_side=True) as tls:
                    tls.settimeout(5)
                    head = b""
                    while b"\r\n\r\n" not in head:
                        chunk = tls.recv(4096)
                        if not chunk:
                            break
                        head += chunk
                    self.requests.append(head.decode("latin-1"))
                    extra = f"Location: {self.location}\r\n" if self.location else ""
                    reply = f"HTTP/1.1 {self.status} X\r\n{extra}Content-Length: 5\r\n\r\n"
                    tls.sendall(reply.encode() + b"body!")
            except (OSError, ssl.SSLError):
                continue

    def close(self):
        self.stopped.set()
        self.thread.join(5)
        self.listener.close()


class TlsResolutionTests(SimpleTestCase):
    """The real connection path: pinned address, verified certificate and hostname."""

    def setUp(self):
        self.directory = tempfile.mkdtemp(dir=".tmp") if os.path.isdir(".tmp") else None
        self.directory = self.directory or tempfile.mkdtemp()
        self.ca_key, self.ca_cert = _authority()
        self.ca_path = os.path.join(self.directory, "ca.pem")
        with open(self.ca_path, "wb") as handle:
            handle.write(self.ca_cert.public_bytes(serialization.Encoding.PEM))

    def serve(self, hostname="lnkd.in", **kwargs):
        key, cert = _leaf(self.ca_key, self.ca_cert, hostname)
        server = _Server(self.directory, cert, key, **kwargs)
        self.addCleanup(server.close)
        return server

    def pinned(self, server):
        return patch.object(
            short, "_addresses", return_value=[(socket.AF_INET, ("127.0.0.1", server.port))]
        )

    def trusting_test_ca(self):
        real = ssl.create_default_context

        def context():
            # The production default context, plus the synthetic CA as a trust anchor.
            ctx = real()
            ctx.load_verify_locations(self.ca_path)
            return ctx

        return patch.object(short.ssl, "create_default_context", side_effect=context)

    def test_the_reported_shape_resolves_in_one_request_to_a_bare_canonical_post(self):
        server = self.serve()
        environment = {"HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9"}
        with self.pinned(server), self.trusting_test_ca(), patch.dict(os.environ, environment):
            self.assertEqual(short.resolve(SHORT), CANONICAL)
        self.assertEqual(server.connections, 1)
        self.assertEqual(len(server.requests), 1)
        request = server.requests[0]
        self.assertTrue(request.startswith("GET /p/Ab3dEf9h HTTP/1.1\r\n"), request)
        self.assertIn("\r\nHost: lnkd.in\r\n", request)

    def test_the_default_context_verifies_the_certificate_and_hostname(self):
        context = ssl.create_default_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_an_untrusted_certificate_fails_before_any_request(self):
        server = self.serve()
        with self.pinned(server), self.assertRaises(short.ShortLinkError) as caught:
            short.resolve(SHORT)
        self.assertEqual(caught.exception.reason, "request")
        server.close()
        self.assertFalse(any(r.startswith("GET") for r in server.requests))  # no HTTP request

    def test_a_trusted_certificate_for_another_host_fails(self):
        server = self.serve(hostname="other.example")
        with (
            self.pinned(server),
            self.trusting_test_ca(),
            self.assertRaises(short.ShortLinkError) as caught,
        ):
            short.resolve(SHORT)
        self.assertEqual(caught.exception.reason, "request")
        server.close()
        self.assertFalse(any(r.startswith("GET") for r in server.requests))

    def test_a_non_redirect_or_a_bad_location_is_the_fallback_and_never_followed(self):
        for status, location, reason in (
            (200, None, "status"),
            (404, None, "status"),
            (301, None, "status"),
            (301, "https://www.linkedin.com/in/synthetic-person/", "target"),
            (302, "http://127.0.0.1/posts/synthetic_abc", "target"),
            (301, "https://169.254.169.254/posts/synthetic_abc", "target"),
        ):
            with self.subTest(status=status, location=location):
                server = self.serve(status=status, location=location)
                with (
                    self.pinned(server),
                    self.trusting_test_ca(),
                    self.assertRaises(short.ShortLinkError) as caught,
                ):
                    short.resolve(SHORT)
                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(str(caught.exception), short.FALLBACK)
                self.assertEqual(server.connections, 1)


def _info(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, "", (address, 443))


class ShapeAndAddressTests(SimpleTestCase):
    def test_only_the_exact_https_share_shape_is_accepted(self):
        self.assertEqual(short.short_link_token(SHORT), "Ab3dEf9h")
        self.assertEqual(short.short_link_token(SHORT + "/?trk=android#x"), "Ab3dEf9h")
        self.assertEqual(short.short_link_token("HTTPS://LNKD.IN/p/Ab3dEf9h"), "Ab3dEf9h")
        for value in (
            "http://lnkd.in/p/Ab3dEf9h",
            "https://user:pw@lnkd.in/p/Ab3dEf9h",
            "https://user@lnkd.in/p/Ab3dEf9h",
            "https://lnkd.in:8443/p/Ab3dEf9h",
            "https://lnkd.in:80/p/Ab3dEf9h",
            "https://lnkd.in:notaport/p/Ab3dEf9h",
            "https://lnkd.in/Ab3dEf9h",
            "https://lnkd.in/p/",
            "https://lnkd.in/p/abc",
            "https://lnkd.in/p/" + "a" * 33,
            "https://lnkd.in/p/Ab3d-Ef9h",
            "https://lnkd.in/p/Ab3dEf9h/extra",
            "https://lnkd.in/p/../d/Ab3dEf9h",
            "https://lnkd.in/p/%41b3dEf9h",
            "https://lnkd.in./p/Ab3dEf9h",
        ):
            with (
                self.subTest(value=value),
                patch.object(short, "_addresses", side_effect=AssertionError("network")),
                self.assertRaises(short.ShortLinkError),
            ):
                short.resolve(value)

    def test_other_hosts_never_take_the_share_link_path(self):
        for value in (
            "https://lnkd.in.example.invalid/p/Ab3dEf9h",
            "https://lnkd.in@example.invalid/p/Ab3dEf9h",
            "https://example.invalid/?u=https://lnkd.in/p/Ab3dEf9h",
            "https://xlnkd.in/p/Ab3dEf9h",
            POST,
        ):
            with self.subTest(value=value):
                self.assertFalse(short.is_short_link(value))

    def test_a_private_or_unresolvable_lnkd_in_fails_closed_without_connecting(self):
        for addresses in (
            ["10.0.0.7"],
            ["127.0.0.1"],
            ["169.254.169.254"],
            ["100.64.0.1"],
            ["::1"],
            ["fd00::1"],
            ["::ffff:10.0.0.7"],
            ["::10.0.0.7"],  # IPv4-compatible
            ["64:ff9b::a00:7"],  # NAT64 of 10.0.0.7
            ["fe80::1%eth0"],
            ["203.0.113.5"],  # documentation range: not globally routable
            ["8.8.8.8", "192.168.1.1"],  # one private answer poisons the set
        ):
            with (
                self.subTest(addresses=addresses),
                patch.object(
                    short.socket, "getaddrinfo", return_value=[_info(a) for a in addresses]
                ),
                patch.object(short.socket, "socket", side_effect=AssertionError("connect")),
                self.assertRaises(short.ShortLinkError) as caught,
            ):
                short.resolve(SHORT)
            self.assertEqual(caught.exception.reason, "private_address")
        with (
            patch.object(short.socket, "getaddrinfo", side_effect=socket.gaierror("no")),
            self.assertRaises(short.ShortLinkError) as caught,
        ):
            short.resolve(SHORT)
        self.assertEqual(caught.exception.reason, "dns")

    def test_an_unavailable_address_family_is_the_fallback_not_an_error(self):
        infos = [_info("8.8.8.8"), _info("2606:4700::1")]
        with (
            patch.object(short.socket, "getaddrinfo", return_value=infos),
            patch.object(short.socket, "socket", side_effect=OSError("no family")),
            self.assertRaises(short.ShortLinkError) as caught,
        ):
            short.resolve(SHORT)
        self.assertEqual(caught.exception.reason, "connect")

    def test_dns_is_for_the_fixed_host_and_ipv4_is_tried_first(self):
        infos = [_info("2606:4700::1"), _info("8.8.8.8")]
        with patch.object(short.socket, "getaddrinfo", return_value=infos) as lookup:
            addresses = short._addresses()
        lookup.assert_called_once_with("lnkd.in", 443, type=socket.SOCK_STREAM)
        self.assertEqual(addresses[0], (socket.AF_INET, ("8.8.8.8", 443)))

    def test_location_is_normalized_by_the_canonical_post_rule(self):
        self.assertEqual(short.canonical_post(LOCATION), CANONICAL)
        self.assertEqual(
            short.canonical_post(
                "https://linkedin.com/feed/update/urn:li:activity:7100000000000000000?x=1"
            ),
            "https://linkedin.com/feed/update/urn:li:activity:7100000000000000000",
        )
        for location in (
            "/posts/synthetic_abc",
            "//www.linkedin.com/posts/synthetic_abc",
            "http://www.linkedin.com/posts/synthetic_abc",
            "https://www.linkedin.com:8443/posts/synthetic_abc",
            "https://user:pw@www.linkedin.com/posts/synthetic_abc",
            "https://www.linkedin.com.example.invalid/posts/synthetic_abc",
            "https://lnkd.in/p/Ab3dEf9h",
            "https://www.linkedin.com/company/datatalks-club/",
            "javascript:alert(1)",
            "https://[::1/posts/x",
        ):
            with self.subTest(location=location), self.assertRaises(short.ShortLinkError):
                short.canonical_post(location)

    def test_logs_name_the_outcome_never_the_link(self):
        with (
            patch.object(short, "_location", return_value=LOCATION),
            self.assertLogs(short.logger, "INFO") as logs,
        ):
            short.resolve(SHORT)
        with (
            patch.object(short, "_addresses", side_effect=short.ShortLinkError("dns")),
            self.assertLogs(short.logger, "INFO") as failed,
            self.assertRaises(short.ShortLinkError),
        ):
            short.resolve(SHORT)
        text = "\n".join(logs.output + failed.output)
        self.assertNotIn("Ab3dEf9h", text)
        self.assertNotIn("synthetic-person", text)


class EvidenceFormTests(Base):
    def submit(self, post_url, *, path="slack-access:application"):
        self.client.force_login(self.applicant)
        return self.client.post(reverse(path), {"action": "linkedin", "post_url": post_url})

    def test_a_share_link_saves_only_the_canonical_post_and_goes_to_review(self):
        application = self.apply()
        with patch.object(short, "_location", return_value=LOCATION) as fetch:
            response = self.submit(SHORT + "?utm_source=share")
        self.assertEqual(response.status_code, 302)
        fetch.assert_called_once_with("Ab3dEf9h")  # one request per submission
        evidence = LinkedInEvidence.objects.get()
        self.assertEqual((evidence.status, evidence.post_url), ("submitted", CANONICAL))
        self.assertEqual(Decision.objects.filter(action="linkedin_submit").count(), 1)
        # The reviewer sees the canonical post, never the share link, and still
        # has to confirm the full checklist; nothing is approved automatically.
        queue = authenticated_studio_client(self.staff).get(reverse("studio:slack-review"))
        self.assertContains(queue, CANONICAL)
        self.assertNotContains(queue, "lnkd.in")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        with self.assertRaises(ValueError):
            services.review_linkedin(self.staff, application.pk, outcome="verify")
        verified = services.review_linkedin(
            self.staff, application.pk, outcome="verify", confirmed=True
        )
        self.assertEqual(verified.status, "verified")
        # A repeat of the same share link after review cannot swap the evidence.
        with patch.object(short, "_location", return_value=LOCATION):
            self.submit(SHORT)
        self.assertEqual(LinkedInEvidence.objects.get().status, "verified")

    def test_a_repeated_share_link_appends_no_second_decision(self):
        self.apply()
        with patch.object(short, "_location", return_value=LOCATION):
            self.submit(SHORT)
            self.submit(SHORT)
        self.assertEqual(Decision.objects.filter(action="linkedin_submit").count(), 1)

    def test_an_unavailable_or_invalid_share_link_asks_for_the_full_post_url(self):
        self.apply()
        for patcher in (
            patch.object(short, "_addresses", side_effect=short.ShortLinkError("dns")),
            patch.object(short, "_location", return_value="https://www.linkedin.com/feed/"),
        ):
            with self.subTest(patcher=patcher), patcher:
                response = self.submit(SHORT)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "We couldn&#x27;t open this LinkedIn share link.")
            self.assertContains(response, "copy its full link")
            self.assertEqual(LinkedInEvidence.objects.get().status, "awaiting")
        with patch.object(short, "_location", side_effect=AssertionError("network")):
            response = self.submit("https://lnkd.in:8443/p/Ab3dEf9h")
        self.assertContains(response, "paste it here")

    def test_full_post_urls_never_touch_the_network(self):
        self.apply()
        with patch.object(short, "_location", side_effect=AssertionError("network")):
            response = self.submit(POST + "?utm_source=share")
            invalid = LinkedInEvidenceForm({"post_url": "https://example.invalid/post"})
            self.assertFalse(invalid.is_valid())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(LinkedInEvidence.objects.get().post_url, POST)
        self.assertIn("Enter a valid LinkedIn post URL", invalid.errors["post_url"][0])

    def test_the_service_never_resolves_a_share_link_itself(self):
        self.apply()
        with (
            patch.object(short, "_location", side_effect=AssertionError("network")),
            self.assertRaises(ValueError),
        ):
            services.submit_linkedin(self.applicant, post_url=SHORT)
