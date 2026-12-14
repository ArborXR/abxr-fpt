#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#
"""Parsing for the device-ownership and HMS checks and the client's command states, kept free of adb so it can be
tested."""

import json
import re

CLIENT_PACKAGE_NAME = "app.xrdm.client"
CLIENT_ADMIN_RECEIVER = "app.xrdm.client/.AdminReceiver"

# Same pattern as the Device Setup App (device repo, SetupApp.Core/Adb.fs, OwnerAppRegex).
_DEVICE_OWNER = re.compile(r"Device Owner:\s*admin=ComponentInfo\{(?P<component>[^}]*)\}")


def parse_device_owner(dumpsys_device_policy):
    """The device owner's component ("package/class") from `dumpsys device_policy`, or None if there isn't one."""
    if "enabled device admins" not in dumpsys_device_policy.lower():
        return None

    match = _DEVICE_OWNER.search(dumpsys_device_policy)
    return match.group("component") if match else None


# What `dpm set-device-owner` says when an account is signed in (AOSP DevicePolicyManagerService).
_ACCOUNTS_REFUSAL = "Not allowed to set the device owner because there are already some accounts on the device"


def is_refused_for_accounts(dpm_output):
    """Whether `dpm set-device-owner` refused because an account is signed in on the device. Checks stdout and
    stderr together: without adb's shell protocol, errors arrive on stdout and the exit code is 0."""
    return _ACCOUNTS_REFUSAL in dpm_output


def is_dpm_failure(returncode, dpm_output):
    """Whether `dpm set-device-owner` failed: a non-zero exit code or, without adb's shell protocol (exit code 0,
    errors on stdout), an exception or error in its output and no "Success:"."""
    if returncode:
        return True
    return "Success:" not in dpm_output and ("Exception" in dpm_output or "Error" in dpm_output)


def is_client_admin(component):
    """Whether a device-owner component is our client's admin receiver, in either short or full form."""
    if not component or "/" not in component:
        return False

    package_name, class_name = component.split("/", 1)
    if class_name.startswith("."):
        class_name = package_name + class_name

    return package_name == CLIENT_PACKAGE_NAME and class_name == f"{CLIENT_PACKAGE_NAME}.AdminReceiver"


def parse_is_hms(oemconfig_query_output, oemconfig_query_error=""):
    """Whether Meta's OEMConfig provider reports the headset as managed by Horizon managed services (HMS):
    True, False, or None when the provider gave no answer.

    Based on the Device Setup App (SetupApp.Core/Adb.fs, GetIsHms): any stderr means no answer, and a managed
    headset's row doesn't contain -1 or "not found". An empty result is also no answer here.
    """
    if oemconfig_query_error.strip() or "Row:" not in oemconfig_query_output:
        return None
    return not ("-1" in oemconfig_query_output or "not found" in oemconfig_query_output)


# The result block `dumpsys activity service xrdm.adb.AdbService '<command>'` prints when the client's AdbService
# took the command. Same pattern as the Device Setup App (SetupApp.Core/Adb.fs, ServiceResultRegex).
_SERVICE_RESULT = re.compile(r"(?m)^SERVICE.*(?:\r\n|[\r\n]).+Client:(?:\r\n|[\r\n])(?P<output>.*)")


def parse_service_result(dumpsys_output):
    """The client's answer to an AdbService command, or None when the service didn't answer (e.g. it isn't
    running yet, so dumpsys prints "No services match") or answered with an error."""
    result = service_answer_line(dumpsys_output)
    return None if result is None or "ERROR" in result else result


def service_answer_line(dumpsys_output):
    """The first line of AdbService's answer to a command ("TAG: <id>", or one of its fixed ERROR lines), or None
    when there's no answer."""
    match = _SERVICE_RESULT.search(dumpsys_output)
    if not match or not match.group("output").strip():
        return None
    return match.group("output").strip()


def refusal_reason(dumpsys_output):
    """Why `dumpsys activity service` shows the client didn't take a command, or None when it doesn't show that:
    AdbService isn't running ("No services match"), or it answered with an ERROR. The reason quotes only
    AdbService's own first answer line, never the command."""
    if "No services match" in dumpsys_output:
        return "AdbService isn't running yet"
    answer = service_answer_line(dumpsys_output)
    if answer and "ERROR" in answer:
        return f"AdbService refused it: {answer}"
    return None


def parse_command_id(service_result):
    """The command id AdbService reports for an accepted command ("... TAG: <id>"), or None."""
    if "TAG: " not in service_result:
        return None
    return service_result.split("TAG: ")[-1].strip() or None


def parse_command_progress(logcat_line, command_id):
    """The message in a `logcat -v tag` line ("I/<command id>: <message>") for this command, or None. The client logs
    progress there and ends with DONE, or a message starting with ERROR."""
    line = logcat_line.rstrip("\r\n")
    if len(line) < 3 or not line[2:].startswith(command_id) or ":" not in line:
        return None
    return line[line.index(":") + 2:]


def parse_command_state(message):
    """A state the client logged for a command, as a dict with superType ("Succeeded", "Failed",
    "TemporarilyFailing", ...), subType (the state's name) and data, or None for anything else, such as DONE."""
    try:
        state = json.loads(message)
    except ValueError:
        return None
    if not isinstance(state, dict) or not isinstance(state.get("superType"), str):
        return None
    return state


# How a command's run ended. Anything else is a step along the way.
FINISHED_SUPER_TYPES = ("Succeeded", "Failed", "Canceled", "Abandoned", "Inapplicable")

_ENROLLMENT_STEPS = {
    "Started": "Starting.",
    "FetchingCaCertificate": "Fetching the server's certificate authority.",
    "WaitingForNetwork": "Waiting for the device to connect to a network.",
    "Enrolling": "Enrolling.",
    "Enrolled": "Enrolled; the client is finishing setup.",
    "CaCertificateNotPinned": "The server's certificate authority doesn't match the enrollment file's fingerprint: the file is for another server, or something between the device and the server answered.",
    "InvalidCaCertificatePin": "The enrollment file's certificate fingerprint isn't valid.",
    "InaccessibleSerial": "The client couldn't read the device's serial number.",
}


def _short(value, limit=200):
    text = value if isinstance(value, str) else json.dumps(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _http_issue_text(issue):
    """A client HttpIssue in a few words: the status code for a response, the error otherwise."""
    if not isinstance(issue, dict):
        return _short(issue)
    if "statusCode" in issue:
        return f"HTTP {issue['statusCode']} from {issue.get('requestUrl', 'the server')}"
    cause = issue.get("cause")
    if isinstance(cause, dict):
        return _short(cause.get("message") or cause.get("type") or cause)
    return _short(cause if cause is not None else issue)


def describe_enrollment_state(state):
    """What a state of the client's BootstrapViaEnrollmentToken command means, for the log."""
    super_type = state.get("superType")
    sub_type = state.get("subType", "")
    data = state.get("data") if isinstance(state.get("data"), dict) else {}

    if super_type == "Succeeded":
        return "Enrolled."
    if sub_type in _ENROLLMENT_STEPS:
        return _ENROLLMENT_STEPS[sub_type]
    if sub_type in ("RetryingRequest", "RetryingCaCertificateRequest"):
        return f"Can't reach the server yet, retrying: {_http_issue_text(data.get('issue'))}."
    if sub_type == "RetryingAfterFailureReadingCaCertificate":
        return f"Couldn't read the server's certificate authority, retrying (a captive portal, or the device's clock?): {_http_issue_text({'cause': data.get('cause')})}."
    if sub_type == "PortalHasNoCaCertificate":
        return f"The server didn't serve a certificate authority ({_http_issue_text(data.get('response'))}): it isn't the self-hosted server the file is for, or a proxy or captive portal answered."
    if sub_type == "BadResponse":
        response = data.get("response")
        status = response.get("statusCode") if isinstance(response, dict) else None
        hint = " The enrollment file may have been deleted in the portal." if status in (401, 403) else ""
        return f"The server turned the enrollment down: {_http_issue_text(response)}.{hint}"
    detail = f" {_short(data)}" if data else ""
    return f"{super_type} {sub_type}.{detail}".replace(" .", ".")


_RELEASE_VERSION = re.compile(r"^\d{4}\.\d+\.\d+$")


def is_newer_version(installed_version, target_version):
    """Whether the installed client is a newer release than the target. False unless both are plain release
    versions (YYYY.W.N, as in the client's release tags)."""
    if not (installed_version and target_version):
        return False
    if not (_RELEASE_VERSION.match(installed_version) and _RELEASE_VERSION.match(target_version)):
        return False
    return tuple(map(int, installed_version.split("."))) > tuple(map(int, target_version.split(".")))


def is_older_firmware(firmware_version, threshold):
    """Whether a dotted firmware version (e.g. "1.97.1234.01") is older than the threshold, compared like the
    Device Setup App's NuGetVersion: an unreadable version counts as 0 (older), and a pre-release suffix
    ("1.98.8888.01-beta") is older than the same release."""
    def parse(version):
        base, _, prerelease = str(version or "").partition("-")
        try:
            return tuple(int(part) for part in base.split(".")), bool(prerelease)
        except ValueError:
            return (0,), False

    (firmware, firmware_prerelease), (minimum, _) = parse(firmware_version), parse(threshold)
    length = max(len(firmware), len(minimum))
    firmware += (0,) * (length - len(firmware))
    minimum += (0,) * (length - len(minimum))
    return firmware < minimum or (firmware == minimum and firmware_prerelease)


def is_downgrade_error(adb_install_output):
    """Whether `adb install` failed because the APK is older than the installed version."""
    return "INSTALL_FAILED_VERSION_DOWNGRADE" in adb_install_output.upper()
