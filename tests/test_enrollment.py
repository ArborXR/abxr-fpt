import contextlib
import io
import json
import shlex
import sys
import tempfile
import time
import types
import unittest

from pathlib import Path
from unittest import mock

try:
    import abxr.apk  # noqa: F401  needs androguard
except ImportError:
    sys.modules["abxr.apk"] = types.SimpleNamespace(get_package_name=lambda path: None)

from abxr import provision  # noqa: E402
from abxr.device import ClientCommandNotTaken, ClientCommandTimeout, Device, DeviceClientDowngradeException, DeviceEnrollException, DeviceInstallException  # noqa: E402
from abxr.device_commands import BootstrapViaEnrollmentToken, WipeClient  # noqa: E402
from abxr.device_policy import describe_enrollment_state, parse_command_state, refusal_reason  # noqa: E402
from abxr.enrollment_file import EnrollmentFile  # noqa: E402
from abxr.log import log  # noqa: E402

TOKEN = "12|secret-enrollment-token"
URL = "https://app.example.internal/self-enroll"
FINGERPRINT = "ab" * 32
ENROLLMENT = EnrollmentFile("enrollment.json", TOKEN, URL, FINGERPRINT)


def state(super_type, sub_type, data=None):
    return json.dumps({"superType": super_type, "subType": sub_type, "data": data or {}})


SUCCEEDED = state("Succeeded", "EmptyOutput")
ENROLLING = state("TemporarilySucceeding", "Enrolling")
NOT_PINNED = state("Failed", "CaCertificateNotPinned")
UNREACHABLE = state("TemporarilyFailing", "RetryingRequest", {"issue": {"type": "Other", "cause": {"message": "Unable to resolve host app.example.internal"}}})
TURNED_DOWN = state("Failed", "BadResponse", {"response": {"type": "Response", "requestMethod": "POST", "requestUrl": URL, "statusCode": 401, "responseText": "Unauthenticated."}})


class EnrollmentStateTest(unittest.TestCase):
    """The states the client logs for BootstrapViaEnrollmentToken, in words an operator can act on."""

    def test_parses_a_state_and_nothing_else(self):
        self.assertEqual("Failed", parse_command_state(NOT_PINNED)["superType"])
        for message in ("DONE", "", "not json", json.dumps(["Failed"]), json.dumps({"subType": "Enrolling"})):
            with self.subTest(message):
                self.assertIsNone(parse_command_state(message))

    def test_describes_the_failures(self):
        self.assertIn("doesn't match the enrollment file's fingerprint", describe_enrollment_state(parse_command_state(NOT_PINNED)))
        self.assertIn("Unable to resolve host app.example.internal", describe_enrollment_state(parse_command_state(UNREACHABLE)))
        turned_down = describe_enrollment_state(parse_command_state(TURNED_DOWN))
        self.assertIn("HTTP 401", turned_down)
        self.assertIn("deleted in the portal", turned_down)
        no_ca = describe_enrollment_state(parse_command_state(state("Failed", "PortalHasNoCaCertificate", {"response": {"statusCode": 404, "requestUrl": URL}})))
        self.assertIn("HTTP 404", no_ca)

    def test_describes_success_and_steps(self):
        self.assertEqual("Enrolled.", describe_enrollment_state(parse_command_state(SUCCEEDED)))
        self.assertEqual("Enrolling.", describe_enrollment_state(parse_command_state(ENROLLING)))
        # The client's generic first state, as a real enrollment logs it.
        self.assertEqual("Starting.", describe_enrollment_state(parse_command_state(state("Executing", "Started"))))

    def test_unknown_state_is_still_described(self):
        described = describe_enrollment_state(parse_command_state(state("Failed", "SomethingNew", {"reason": "x"})))
        self.assertIn("Failed SomethingNew", described)
        self.assertIn('"reason"', described)

    def test_long_details_are_cut(self):
        described = describe_enrollment_state(parse_command_state(state("Failed", "SomethingNew", {"text": "x" * 1000})))
        self.assertLess(len(described), 300)


def make_device():
    device = Device.__new__(Device)  # no adb
    device.serial = "SERIAL"
    return device


class FakeWait:
    """Stands in for following the client's log: hands each message to on_message, then returns the last one."""

    def __init__(self, messages=(), timeout=False):
        self.messages = list(messages)
        self.timeout = timeout
        self.calls = []

    def __call__(self, command_id, timeout_seconds, on_message=None):
        self.calls.append((command_id, timeout_seconds))
        for message in self.messages:
            if on_message:
                on_message(message)
        if self.timeout:
            raise ClientCommandTimeout("timed out", self.messages[-1] if self.messages else None)
        return self.messages[-1] if self.messages else None


class DeviceEnrollTest(unittest.TestCase):
    """Device.enroll: hand the client the enrollment once, then decide from the state the enrollment ended in."""

    def setUp(self):
        self.device = make_device()
        self.submitted = []
        self.submit_errors = []
        self.device._submit_client_command = self.submit
        self.device.start_client_app = mock.Mock()
        sleep = mock.patch("abxr.device.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def submit(self, command):
        self.submitted.append(command)
        if self.submit_errors:
            raise self.submit_errors.pop(0)
        return "TAG: abc", "abc"

    def enroll(self, wait, timeout_seconds=30):
        self.device._wait_for_client_command = wait
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.device.enroll(ENROLLMENT, timeout_seconds=timeout_seconds)
        return output.getvalue()

    def test_enrolled(self):
        wait = FakeWait([ENROLLING, SUCCEEDED])
        output = self.enroll(wait)
        self.assertEqual(1, len(self.submitted))
        command = self.submitted[0]
        self.assertIsInstance(command, BootstrapViaEnrollmentToken)
        self.assertEqual((TOKEN, URL, FINGERPRINT), (command.token, command.url, command.ca_certificate_sha256))
        self.assertEqual([("abc", 30)], wait.calls)
        self.assertIn("Enrollment: Enrolling.", output)
        self.assertIn("Enrolled.", output)

    def test_failure_says_why_and_isnt_retried(self):
        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(FakeWait([NOT_PINNED]))
        self.assertIn("doesn't match the enrollment file's fingerprint", str(raised.exception))
        self.assertEqual(1, len(self.submitted))

    def test_still_retrying_at_the_timeout(self):
        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(FakeWait([UNREACHABLE], timeout=True), timeout_seconds=5)
        message = str(raised.exception)
        self.assertIn("wasn't enrolled after 5 s", message)
        self.assertIn("Unable to resolve host", message)
        self.assertEqual(1, len(self.submitted))

    def test_timeout_before_any_state(self):
        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(FakeWait([], timeout=True), timeout_seconds=5)
        self.assertNotIn("Last step", str(raised.exception))

    def test_steps_are_logged_but_not_the_final_failure(self):
        with self.assertRaises(DeviceEnrollException):
            output = io.StringIO()
            self.device._wait_for_client_command = FakeWait([UNREACHABLE, NOT_PINNED])
            with contextlib.redirect_stdout(output):
                self.device.enroll(ENROLLMENT, timeout_seconds=30)
        self.assertIn("Enrollment: Can't reach the server yet", output.getvalue())
        self.assertNotIn("Enrollment: The server's certificate authority", output.getvalue())

    def test_done_without_a_state_isnt_success(self):
        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(FakeWait([]))
        self.assertIn("without a result", str(raised.exception))

    def test_handing_over_is_retried_with_a_client_restart(self):
        self.submit_errors = [ClientCommandNotTaken("No services match"), ClientCommandNotTaken("No services match")]
        self.enroll(FakeWait([SUCCEEDED]))
        self.assertEqual(3, len(self.submitted))
        self.assertEqual(2, self.device.start_client_app.call_count)

    def test_gives_up_handing_over_after_four_tries(self):
        self.submit_errors = [ClientCommandNotTaken("No services match")] * 4
        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(FakeWait([SUCCEEDED]))
        self.assertIn("didn't take the enrollment", str(raised.exception))
        self.assertEqual(4, len(self.submitted))

    def test_a_command_the_client_took_is_never_sent_again(self):
        # Taken, but with no id to follow: a second command would be a second enrollment.
        self.submit_errors = [Exception("AdbService took the command but didn't report a command id.")]
        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(FakeWait([SUCCEEDED]))
        self.assertIn("didn't report a command id", str(raised.exception))
        self.assertEqual(1, len(self.submitted))
        self.device.start_client_app.assert_not_called()

    def test_judged_by_the_last_state_not_the_last_line(self):
        self.enroll(FakeWait([ENROLLING, SUCCEEDED, "Bootstrap finished"]))
        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(FakeWait([NOT_PINNED, "Bootstrap finished"]))
        self.assertIn("fingerprint", str(raised.exception))

    def test_losing_the_log_is_a_failure(self):
        def wait(command_id, timeout_seconds, on_message=None):
            raise Exception("logcat stopped before command abc finished.")

        with self.assertRaises(DeviceEnrollException) as raised:
            self.enroll(wait)
        self.assertIn("logcat stopped", str(raised.exception))


SERVICE_ANSWER = "SERVICE app.xrdm.client/xrdm.adb.AdbService 3f2a pid=4242 user=0\n  Client:\n{}\n"


class SubmitClientCommandTest(unittest.TestCase):
    def submit(self, command, stdout, returncode=0, stderr=""):
        device = make_device()
        device._start_adb_service = mock.Mock()
        answer = mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)
        with mock.patch("abxr.device.subprocess.run", return_value=answer) as run:
            try:
                device._submit_client_command(command)
                return run, None
            except Exception as e:
                return run, e

    def test_refused_command_is_reported_without_the_token(self):
        command = BootstrapViaEnrollmentToken(TOKEN, URL, FINGERPRINT)
        command_json = json.dumps(command.to_dict())
        for echoed in (command_json, shlex.quote(command_json)):
            with self.subTest(echoed[:1]):
                _, error = self.submit(command, f"No services match: {echoed}")
                self.assertIsInstance(error, ClientCommandNotTaken)
                self.assertIn("isn't running", str(error))
                self.assertNotIn(TOKEN, str(error))

    def test_taken_command_returns_its_id(self):
        _, error = self.submit(BootstrapViaEnrollmentToken(TOKEN), SERVICE_ANSWER.format("TAG: abc"))
        self.assertIsNone(error)

    def test_a_tag_is_followed_whatever_adbs_exit_code(self):
        # The client took it: its id is the only way to follow the enrollment.
        device = make_device()
        device._start_adb_service = mock.Mock()
        answer = mock.Mock(returncode=1, stdout=SERVICE_ANSWER.format("TAG: abc"), stderr="warning")
        with mock.patch("abxr.device.subprocess.run", return_value=answer):
            self.assertEqual("abc", device._submit_client_command(BootstrapViaEnrollmentToken(TOKEN))[1])

    def test_only_a_clear_refusal_is_not_taken(self):
        # Only these mean the client didn't get the command, so handing it over again can't enroll twice.
        command = BootstrapViaEnrollmentToken(TOKEN)
        for stdout in ("No services match: xrdm.adb.AdbService", SERVICE_ANSWER.format("ERROR: Rate limit exceeded - 1/s")):
            with self.subTest(stdout[:20]):
                self.assertIsInstance(self.submit(command, stdout)[1], ClientCommandNotTaken)

    def test_anything_else_may_have_reached_the_client(self):
        command = BootstrapViaEnrollmentToken(TOKEN)
        for name, (stdout, returncode) in {"adb failed": ("", 1), "unreadable answer": ("garbled", 0), "taken without an id": (SERVICE_ANSWER.format("ok"), 0)}.items():
            with self.subTest(name):
                error = self.submit(command, stdout, returncode=returncode, stderr="error: device offline" if returncode else "")[1]
                self.assertIsNotNone(error)
                self.assertNotIsInstance(error, ClientCommandNotTaken)

    def test_errors_about_an_enrollment_never_quote_adb_or_the_client(self):
        url = "https://svc:pa55@app.example.internal/self-enroll"
        command = BootstrapViaEnrollmentToken(TOKEN, url)
        # The client can echo any part of its input: whole, cut inside the token or the password, or escaped.
        echoes = [
            f'"token":{{"secretValue":"{TOKEN}"}},"url":"{url}"',
            f'..."secretValue":"{TOKEN[:9]}',
            '..."url":"https://svc:pa5',
            json.dumps(TOKEN),
        ]
        for echo in echoes:
            for stdout, returncode in (
                (SERVICE_ANSWER.format(f"ERROR: Failed deserializing single argument\nJSON input: {echo}"), 0),
                (echo, 1),
                (SERVICE_ANSWER.format(f"no tag {echo}"), 0),
            ):
                with self.subTest(echo=echo[:12], returncode=returncode):
                    error = str(self.submit(command, stdout, returncode=returncode, stderr=echo)[1])
                    self.assertNotIn(TOKEN[:9], error)
                    self.assertNotIn("pa5", error)
        self.assertNotIn("pa55", repr(command))
        self.assertIn("app.example.internal", repr(command))

    def test_refusal_says_why_from_adb_services_own_line(self):
        _, error = self.submit(BootstrapViaEnrollmentToken(TOKEN), SERVICE_ANSWER.format("ERROR: Rate limit exceeded - 1 per second"))
        self.assertIn("AdbService refused it: ERROR: Rate limit exceeded - 1 per second", str(error))

    def test_errors_about_other_commands_still_quote_adb(self):
        _, error = self.submit(WipeClient(), "", returncode=1, stderr="error: device offline")
        self.assertIn("adb exited with 1", str(error))
        self.assertIn("device offline", str(error))

    def test_refusal_reason(self):
        self.assertEqual("AdbService isn't running yet", refusal_reason("No services match: xrdm.adb.AdbService"))
        self.assertIn("ERROR: Must provide", refusal_reason(SERVICE_ANSWER.format("ERROR: Must provide a single argument")))
        self.assertIsNone(refusal_reason(SERVICE_ANSWER.format("TAG: abc")))
        self.assertIsNone(refusal_reason(""))

    def test_the_command_reaches_the_device_shell_as_one_argument(self):
        # adb runs it through the device's shell: a quote in an enrollment file can't end the argument early.
        command = BootstrapViaEnrollmentToken("tok'en", "https://x.internal/'; reboot; '", FINGERPRINT)
        run, _ = self.submit(command, "")
        shell_argument = run.call_args.args[0][-1]
        self.assertEqual([json.dumps(command.to_dict())], shlex.split(shell_argument))

    def test_adb_service_not_starting_is_not_taken(self):
        device = make_device()
        device._start_adb_service = mock.Mock(side_effect=Exception("Failed to start the client's AdbService."))
        with self.assertRaises(ClientCommandNotTaken):
            device._submit_client_command(BootstrapViaEnrollmentToken(TOKEN))


class FakeLogcat:
    def __init__(self, lines, hang=False):
        self.lines = lines
        self.hang = hang
        self.stderr = iter(())

    @property
    def stdout(self):
        def generate():
            yield from self.lines
            if self.hang:
                time.sleep(5)
        return generate()

    def kill(self):
        pass

    def wait(self):
        pass


class WaitForClientCommandTest(unittest.TestCase):
    """Following a command in the client's log returns its final state, and keeps the last one at a timeout."""

    def wait(self, logcat, timeout_seconds=5):
        seen = []
        with mock.patch("abxr.device.subprocess.Popen", return_value=logcat):
            result = make_device()._wait_for_client_command("abc", timeout_seconds, seen.append)
        return result, seen

    def test_returns_the_last_state_before_done(self):
        result, seen = self.wait(FakeLogcat([f"I/abc: {ENROLLING}\n", "I/other: noise\n", f"I/abc: {SUCCEEDED}\n", "I/abc: DONE\n"]))
        self.assertEqual(SUCCEEDED, result)
        self.assertEqual([ENROLLING, SUCCEEDED], seen)

    def test_timeout_keeps_the_last_state(self):
        with mock.patch("abxr.device.subprocess.Popen", return_value=FakeLogcat([f"I/abc: {UNREACHABLE}\n"], hang=True)):
            with self.assertRaises(ClientCommandTimeout) as raised:
                make_device()._wait_for_client_command("abc", 0.5)
        self.assertEqual(UNREACHABLE, raised.exception.last_message)


class FakeApk:
    def __init__(self, path, version):
        self.path = Path(path)
        self.version = version


class FakeHeadset:
    def __init__(self, client_version=None, quest=False, free=10 * 1024 ** 3, install_error=None, enroll_error=None, hms=False):
        self.client_version = client_version
        self.quest = quest
        self.hms = hms
        self.free = free
        self.install_error = install_error
        self.enroll_error = enroll_error
        self.calls = []

    def __str__(self):
        return "fake"

    def is_quest(self):
        return self.quest

    def is_vive_flow(self):
        return False

    def is_hms(self):
        return self.hms

    def free_space_bytes(self):
        self.calls.append("free_space")
        return self.free

    def set_quest_sleep_enabled(self, enabled):
        self.calls.append(("sleep", enabled))

    def set_quest_guardian_enabled(self, enabled):
        self.calls.append(("guardian", enabled))

    def abxr_client_version(self):
        return self.client_version

    def is_packaged_installed(self, package_name):
        return package_name == "app.xrdm.client" and self.client_version is not None

    def install_client_apk(self, path, keep_newer_installed, label="ArborXR client"):
        self.calls.append(("install", keep_newer_installed))
        if self.install_error:
            raise self.install_error
        self.client_version = "2026.48.1"
        return True

    def start_client_app(self):
        self.calls.append("start_client_app")

    def set_device_owner(self):
        self.calls.append("set_device_owner")

    def wipe_client(self):
        self.calls.append("wipe_client")

    def enroll(self, enrollment, timeout_seconds):
        self.calls.append(("enroll", enrollment.token, timeout_seconds))
        if self.enroll_error:
            raise self.enroll_error


class EnrollDeviceTest(unittest.TestCase):
    """enroll_device: the client, device owner, then the enrollment. No launcher, no package content."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "app.xrdm.client_2026.48.1.apk"
        path.write_bytes(b"x" * 1024)
        self.apk = FakeApk(path, "2026.48.1")
        self.args = types.SimpleNamespace(skip_space_check=False, enroll_timeout=30)

    def enroll(self, headset):
        with contextlib.redirect_stdout(io.StringIO()):
            return provision.enroll_device(headset, ENROLLMENT, self.apk, self.args, log)

    def test_fresh_headset(self):
        headset = FakeHeadset()
        self.assertEqual((True, None), self.enroll(headset))
        self.assertEqual(["free_space", ("install", False), "start_client_app", "set_device_owner", ("enroll", TOKEN, 30)], headset.calls)

    def test_headset_with_a_client_is_wiped_before_it_enrolls(self):
        headset = FakeHeadset(client_version="2026.40.0")
        self.assertEqual((True, None), self.enroll(headset))
        self.assertLess(headset.calls.index("wipe_client"), headset.calls.index(("enroll", TOKEN, 30)))

    def test_quest_sleep_and_guardian_are_off_while_it_runs_and_back_on_after(self):
        headset = FakeHeadset(quest=True, enroll_error=DeviceEnrollException("no"))
        self.enroll(headset)
        self.assertEqual([("sleep", False), ("guardian", False)], headset.calls[1:3])
        self.assertEqual([("sleep", True), ("guardian", True)], headset.calls[-2:])

    def test_failed_enrollment_is_reported_and_not_cleaned_up(self):
        headset = FakeHeadset(enroll_error=DeviceEnrollException("SERIAL didn't enroll: certificate"))
        self.assertEqual((False, "Enroll failed"), self.enroll(headset))
        self.assertNotIn("wipe_client", headset.calls)

    def test_failed_install_cleans_up(self):
        headset = FakeHeadset(client_version="2026.40.0", install_error=DeviceInstallException("adb"))
        self.assertEqual((False, "Install failed"), self.enroll(headset))
        self.assertEqual("wipe_client", headset.calls[-1])
        self.assertNotIn(("enroll", TOKEN, 30), headset.calls)

    def test_full_headset_is_refused_before_anything_changes(self):
        headset = FakeHeadset(free=1)
        self.assertEqual((False, "Headset full"), self.enroll(headset))
        self.assertEqual(["free_space"], headset.calls)

    def test_hms_headset_is_refused_before_anything_changes(self):
        headset = FakeHeadset(client_version="2026.48.0", quest=True, hms=True)
        self.assertEqual((False, "Enroll failed"), self.enroll(headset))
        # Not even sleep and Guardian: it leaves as it came.
        self.assertEqual(["free_space"], headset.calls)

    def test_quest_refused_for_space_leaves_sleep_and_guardian_alone(self):
        headset = FakeHeadset(quest=True, free=1)
        self.assertEqual((False, "Headset full"), self.enroll(headset))
        self.assertEqual(["free_space"], headset.calls)

    def test_space_check_can_be_skipped(self):
        self.args.skip_space_check = True
        headset = FakeHeadset(free=1)
        self.assertEqual((True, None), self.enroll(headset))
        self.assertNotIn("free_space", headset.calls)

    def test_newer_client_on_the_headset_is_refused_before_anything_changes(self):
        headset = FakeHeadset(client_version="2026.50.0")
        self.assertEqual((False, "Client is newer"), self.enroll(headset))
        self.assertEqual(["free_space"], headset.calls)

    def test_downgrade_refusal_is_a_known_failure(self):
        headset = FakeHeadset(client_version="2026.50.0-dev", install_error=DeviceClientDowngradeException("newer"))
        self.assertEqual((False, "Client is newer"), self.enroll(headset))
        self.assertNotIn("wipe_client", headset.calls)


class ParseArgsTest(unittest.TestCase):
    def parse(self, *argv):
        with contextlib.redirect_stderr(io.StringIO()):
            return provision.parse_args(list(argv))[1]

    def test_enrollment_file_with_a_client(self):
        args = self.parse("-e", "enrollment.json", "-c", "client.apk")
        self.assertEqual("enrollment.json", args.enrollment_file)
        self.assertEqual(provision.ENROLL_TIMEOUT_SECONDS, args.enroll_timeout)

    def test_enrollment_file_with_device_serial_runs_once(self):
        self.assertTrue(self.parse("-e", "enrollment.json", "-s", "SERIAL").once)

    def test_enroll_timeout(self):
        self.assertEqual(60, self.parse("-e", "enrollment.json", "--enroll-timeout", "60").enroll_timeout)

    def test_rejected_combinations(self):
        for argv in (["-e", "e.json", "-p", "package.zip"], ["-e", "e.json", "-o"], ["-e", "e.json", "--enroll-timeout", "0"]):
            with self.subTest(argv), self.assertRaises(SystemExit):
                self.parse(*argv)

    def test_packages_still_work_without_an_enrollment_file(self):
        args = self.parse("-p", "package.zip", "-o")
        self.assertIsNone(args.enrollment_file)


class GetEnrollmentInputsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.enrollment_path = self.directory / "enrollment.json"
        self.enrollment_path.write_text(json.dumps({"token": TOKEN, "url": URL}))
        self.client_path = self.directory / "app.xrdm.client_2026.48.1.apk"
        self.client_path.write_bytes(b"apk")
        override = mock.patch.object(provision, "CLIENT_OVERRIDE_PATH", self.directory / "client")
        override.start()
        self.addCleanup(override.stop)

    def inputs(self, enrollment_file, client):
        args = types.SimpleNamespace(enrollment_file=str(enrollment_file), client=client and str(client))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            return provision.get_enrollment_inputs(args), output.getvalue()

    def test_file_and_client(self):
        (enrollment, client_apk), _ = self.inputs(self.enrollment_path, self.client_path)
        self.assertEqual(TOKEN, enrollment.token)
        self.assertEqual("2026.48.1", client_apk.version)

    def test_client_from_the_client_folder(self):
        folder = self.directory / "client"
        folder.mkdir()
        (folder / "app.xrdm.client_2026.49.0.apk").write_bytes(b"apk")
        (_, client_apk), _ = self.inputs(self.enrollment_path, None)
        self.assertEqual("2026.49.0", client_apk.version)

    def test_exits_without_a_client(self):
        with self.assertRaises(SystemExit) as raised:
            self.inputs(self.enrollment_path, None)
        self.assertEqual(1, raised.exception.code)

    def test_exits_when_the_client_is_missing(self):
        with self.assertRaises(SystemExit):
            self.inputs(self.enrollment_path, self.directory / "missing.apk")

    def test_exits_on_a_bad_enrollment_file_without_showing_the_token(self):
        self.enrollment_path.write_text(json.dumps({"token": TOKEN, "url": "ftp://x"}))
        output = io.StringIO()
        args = types.SimpleNamespace(enrollment_file=str(self.enrollment_path), client=str(self.client_path))
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
            provision.get_enrollment_inputs(args)
        self.assertIn("url", output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())


if __name__ == "__main__":
    unittest.main()
