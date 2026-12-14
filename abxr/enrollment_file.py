#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#
"""Enrollment files from the ArborXR portal (a group's or the organization's Enrollment page).

An enrollment file holds what a provisioning QR code carries: the enrollment token and, outside production, the
enrollment URL, plus the fingerprint of a self-hosted portal's certificate authority when devices don't trust it yet.
The "HTC VIVE Business Device Management System" type is exactly that JSON object. The "Meta Horizon managed services"
type wraps it in Android provisioning extras, under android.app.extra.PROVISIONING_ADMIN_EXTRAS_BUNDLE.

The token enrolls any device into the file's organization and group until the file is deleted in the portal, so this
module never prints it.
"""

import json
import re

from pathlib import Path
from urllib.parse import urlparse

ADMIN_EXTRAS_BUNDLE = "android.app.extra.PROVISIONING_ADMIN_EXTRAS_BUNDLE"

_SHA256_HEX = re.compile(r"^[0-9a-fA-F]{64}$")


class EnrollmentFileError(Exception):
    pass


class EnrollmentFile:
    def __init__(self, path, token, url=None, ca_certificate_sha256=None):
        self.path = Path(path)
        self.token = token
        self.url = url
        self.ca_certificate_sha256 = ca_certificate_sha256

    def server(self):
        """Where devices enroll, for the log: the URL's host, or ArborXR's cloud when the file has no URL."""
        if not self.url:
            return "ArborXR (cloud)"
        # The host and port only: a url can carry a user and password.
        parsed = urlparse(self.url)
        return f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname

    def describe(self):
        pinned = ", certificate authority pinned" if self.ca_certificate_sha256 else ""
        return f"{self.path.name}: enrolls into {self.server()}{pinned}"

    def __repr__(self):
        return f"EnrollmentFile(path={self.path.name}, server={self.server()})"


def _is_http_url(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        parsed.port  # raises on a port that isn't a number
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def parse_enrollment_file(text, path="enrollment file"):
    """An EnrollmentFile from the file's text. Raises EnrollmentFileError, without the token, when it isn't one."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise EnrollmentFileError(f"{path} isn't JSON ({e}). Download the enrollment file again from the portal.")
    if not isinstance(data, dict):
        raise EnrollmentFileError(f"{path} isn't an enrollment file: it should hold a JSON object.")

    # A Meta Horizon managed services file: the enrollment data is its admin extras bundle.
    if ADMIN_EXTRAS_BUNDLE in data:
        data = data[ADMIN_EXTRAS_BUNDLE]
        if not isinstance(data, dict):
            raise EnrollmentFileError(f"{path}: {ADMIN_EXTRAS_BUNDLE} should be a JSON object.")

    token = data.get("token")
    if not isinstance(token, str) or not token.strip():
        raise EnrollmentFileError(f"{path} has no enrollment token. Download the enrollment file again from the portal.")

    url = data.get("url")
    if url is not None:
        if not _is_http_url(url):
            raise EnrollmentFileError(f"{path}: url should be the portal's http(s) enrollment address.")

    ca_certificate_sha256 = data.get("caCertificateSha256")
    if ca_certificate_sha256 is not None:
        if not isinstance(ca_certificate_sha256, str) or not _SHA256_HEX.match(ca_certificate_sha256):
            raise EnrollmentFileError(f"{path}: caCertificateSha256 should be a SHA-256 fingerprint (64 hex digits).")

    return EnrollmentFile(path, token.strip(), url, ca_certificate_sha256)


def load_enrollment_file(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise EnrollmentFileError(f"Couldn't read the enrollment file {path}: {e.strerror or e}")
    except UnicodeDecodeError:
        raise EnrollmentFileError(f"{path} isn't an enrollment file: it isn't text.")
    return parse_enrollment_file(text, path)
