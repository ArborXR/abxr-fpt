import json
import tempfile
import unittest

from pathlib import Path

from abxr.device_commands import BootstrapViaEnrollmentToken
from abxr.enrollment_file import ADMIN_EXTRAS_BUNDLE, EnrollmentFileError, load_enrollment_file, parse_enrollment_file

TOKEN = "12|secret-enrollment-token"
FINGERPRINT = "ab" * 32
URL = "https://app.example.internal/self-enroll"


class ParseEnrollmentFileTest(unittest.TestCase):
    """The portal's enrollment files: the same data a provisioning QR code carries."""

    def test_self_hosted_file(self):
        # The "HTC VIVE Business Device Management System" type, from a self-hosted portal.
        enrollment = parse_enrollment_file(json.dumps({"token": TOKEN, "url": URL, "caCertificateSha256": FINGERPRINT}))
        self.assertEqual(TOKEN, enrollment.token)
        self.assertEqual(URL, enrollment.url)
        self.assertEqual(FINGERPRINT, enrollment.ca_certificate_sha256)
        self.assertEqual("app.example.internal", enrollment.server())

    def test_cloud_file_has_only_a_token(self):
        enrollment = parse_enrollment_file(json.dumps({"token": TOKEN}))
        self.assertIsNone(enrollment.url)
        self.assertIsNone(enrollment.ca_certificate_sha256)
        self.assertEqual("ArborXR (cloud)", enrollment.server())

    def test_meta_hms_file_is_read_from_its_admin_extras_bundle(self):
        hms = {
            "android.app.extra.PROVISIONING_DEVICE_ADMIN_COMPONENT_NAME": "app.xrdm.client/.AdminReceiver",
            ADMIN_EXTRAS_BUNDLE: {"token": TOKEN, "url": URL},
        }
        enrollment = parse_enrollment_file(json.dumps(hms))
        self.assertEqual(TOKEN, enrollment.token)
        self.assertEqual(URL, enrollment.url)

    def test_server_is_the_host_and_port_without_a_user_or_password(self):
        enrollment = parse_enrollment_file(json.dumps({"token": TOKEN, "url": "https://svc:pa55@app.example.internal:8443/self-enroll"}))
        self.assertEqual("app.example.internal:8443", enrollment.server())
        self.assertNotIn("pa55", enrollment.describe())

    def test_token_is_trimmed(self):
        self.assertEqual(TOKEN, parse_enrollment_file(json.dumps({"token": f"  {TOKEN}\n"})).token)

    def test_rejects_what_isnt_an_enrollment_file(self):
        cases = {
            "not json": "not json",
            "a list": json.dumps([TOKEN]),
            "no token": json.dumps({"url": URL}),
            "empty token": json.dumps({"token": "  "}),
            "token not a string": json.dumps({"token": 12}),
            "bundle not an object": json.dumps({ADMIN_EXTRAS_BUNDLE: TOKEN}),
            "url not http": json.dumps({"token": TOKEN, "url": "ftp://app.example.internal"}),
            "url without a host": json.dumps({"token": TOKEN, "url": "https://"}),
            "url not a string": json.dumps({"token": TOKEN, "url": 5}),
            "url with a bad port": json.dumps({"token": TOKEN, "url": "https://app.example.internal:abc/self-enroll"}),
            "url with no host": json.dumps({"token": TOKEN, "url": "https://user@/self-enroll"}),
            "short fingerprint": json.dumps({"token": TOKEN, "caCertificateSha256": "abcd"}),
            "fingerprint not hex": json.dumps({"token": TOKEN, "caCertificateSha256": "zz" * 32}),
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(EnrollmentFileError):
                parse_enrollment_file(text)

    def test_errors_never_show_the_token(self):
        for text in (json.dumps({"token": TOKEN, "url": "ftp://x"}), json.dumps({"token": TOKEN, "caCertificateSha256": "x"})):
            with self.assertRaises(EnrollmentFileError) as raised:
                parse_enrollment_file(text)
            self.assertNotIn(TOKEN, str(raised.exception))

    def test_repr_and_description_never_show_the_token(self):
        enrollment = parse_enrollment_file(json.dumps({"token": TOKEN, "url": URL, "caCertificateSha256": FINGERPRINT}), "group.json")
        self.assertNotIn(TOKEN, repr(enrollment))
        self.assertNotIn(TOKEN, enrollment.describe())
        self.assertEqual("group.json: enrolls into app.example.internal, certificate authority pinned", enrollment.describe())


class LoadEnrollmentFileTest(unittest.TestCase):
    def test_loads_a_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "enrollment.json"
            path.write_text(json.dumps({"token": TOKEN, "url": URL}))
            self.assertEqual(TOKEN, load_enrollment_file(path).token)

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(EnrollmentFileError):
            load_enrollment_file(Path(directory) / "missing.json")

    def test_binary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.zip"
            path.write_bytes(b"PK\x03\x04\xff\xfe\x00")
            with self.assertRaises(EnrollmentFileError):
                load_enrollment_file(path)


class BootstrapViaEnrollmentTokenTest(unittest.TestCase):
    """The client's BootstrapViaEnrollmentToken input: the token as a Secret, the rest only when set."""

    def test_self_hosted(self):
        command = BootstrapViaEnrollmentToken(TOKEN, URL, FINGERPRINT)
        self.assertEqual(
            {
                "type": "BootstrapViaEnrollmentToken",
                "input": {"token": {"secretValue": TOKEN}, "url": URL, "caCertificateSha256": FINGERPRINT},
            },
            command.to_dict(),
        )

    def test_cloud_leaves_out_url_and_fingerprint(self):
        self.assertEqual({"token": {"secretValue": TOKEN}}, BootstrapViaEnrollmentToken(TOKEN).to_dict()["input"])

    def test_repr_never_shows_the_token(self):
        self.assertNotIn(TOKEN, repr(BootstrapViaEnrollmentToken(TOKEN, URL, FINGERPRINT)))


if __name__ == "__main__":
    unittest.main()
