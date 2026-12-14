from urllib.parse import urlparse


class WipeClient:
    def __init__(self):
        pass

    def __repr__(self):
        return f"WipeClient()"

    def to_dict(self):
        return {
            "type": "WipeClient",
            "input": {}
        }


def redact_url(url):
    """A url without the user and password it can carry, for the log."""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return "<url>"
    if parsed.username is None and parsed.password is None:
        return url
    host = parsed.hostname or ""
    return parsed._replace(netloc=f"{host}:{port}" if port else host).geturl()


class BootstrapViaEnrollmentToken:
    """Enroll with an enrollment token, as a QR code or enrollment file does. The client reports each step of the
    enrollment itself under this command, so unlike BootstrapViaJsonFile its result says whether the device enrolled.
    The token is never shown: the client logs it hidden, and repr() leaves it out."""

    def __init__(self, token, url=None, ca_certificate_sha256=None):
        self.token = token
        self.url = url
        self.ca_certificate_sha256 = ca_certificate_sha256

    def __repr__(self):
        return f"BootstrapViaEnrollmentToken(url={redact_url(self.url) if self.url else None})"

    def redact(self, text):
        """text with the token, and any user and password in the url, taken out: for errors that quote the client."""
        if self.token:
            text = text.replace(self.token, "<token>")
        if self.url:
            text = text.replace(self.url, redact_url(self.url))
        return text

    def to_dict(self):
        command_input = {"token": {"secretValue": self.token}}
        if self.url:
            command_input["url"] = self.url
        if self.ca_certificate_sha256:
            command_input["caCertificateSha256"] = self.ca_certificate_sha256
        return {
            "type": "BootstrapViaEnrollmentToken",
            "input": command_input
        }


class BootstrapViaJsonFile:
    def __init__(self, file_location):
        self.file_location = file_location

    def __repr__(self):
        return f"BootstrapViaJsonFile(file_location={self.file_location})"

    def to_dict(self):
        return {
            "type": "BootstrapViaJsonFile",
            "input": {
                "file": self.file_location
            }
        }
