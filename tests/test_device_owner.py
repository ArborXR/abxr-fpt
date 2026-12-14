import sys
import types
import unittest

from unittest import mock

try:
    import abxr.apk  # noqa: F401  needs androguard
except ImportError:
    sys.modules["abxr.apk"] = types.SimpleNamespace(get_package_name=lambda path: None)

from abxr.device import Device, DeviceSetDeviceOwnerException  # noqa: E402
from abxr.device_policy import is_dpm_failure, is_refused_for_accounts  # noqa: E402

ACCOUNTS = "java.lang.IllegalStateException: Not allowed to set the device owner because there are already some accounts on the device"
SUCCESS = "Success: Device owner set to package ComponentInfo{app.xrdm.client/app.xrdm.client.AdminReceiver}\nActive admin set to component {app.xrdm.client/app.xrdm.client.AdminReceiver}\n"


def adb(returncode=0, stdout="", stderr=""):
    return mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)


def make_device(model):
    device = Device.__new__(Device)  # no adb
    device.serial = "SERIAL"
    device.model_name = model
    device.grant_client_permissions = mock.Mock()
    device.device_owner = mock.Mock(return_value=None)
    return device


class SetDeviceOwnerTest(unittest.TestCase):
    """`dpm set-device-owner`: an account on the device stops the run, except where the tool can remove it."""

    def set_owner(self, device, *answers):
        with mock.patch("abxr.device.subprocess.run", side_effect=list(answers)) as run, mock.patch("abxr.device.log"):
            device.set_device_owner()
        return run

    def test_phone_with_an_account_stops_with_a_clear_error(self):
        device = make_device("SM-G970U1")
        with self.assertRaises(DeviceSetDeviceOwnerException) as raised:
            self.set_owner(device, adb(255, stderr=f"Exception occurred while executing 'set-device-owner':\n{ACCOUNTS}"))
        self.assertIn("has an account signed in", str(raised.exception))
        self.assertIn("factory reset", str(raised.exception))

    def test_refusal_on_stdout_with_exit_code_0_still_stops(self):
        # Without adb's shell protocol, errors arrive on stdout and the exit code is 0.
        with self.assertRaises(DeviceSetDeviceOwnerException):
            self.set_owner(make_device("Pixel 7"), adb(0, stdout=ACCOUNTS))

    def test_phone_without_accounts(self):
        run = self.set_owner(make_device("SM-G970U1"), adb(0, stdout=SUCCESS))
        self.assertEqual(1, run.call_count)

    def test_any_other_refusal_stops(self):
        with self.assertRaises(DeviceSetDeviceOwnerException) as raised:
            self.set_owner(make_device("SM-G970U1"), adb(255, stderr="Trying to set the device owner, but the user is not in the initial setup"))
        self.assertIn("Failed to set device owner", str(raised.exception))

    def test_other_refusal_on_stdout_with_exit_code_0_stops(self):
        with self.assertRaises(DeviceSetDeviceOwnerException) as raised:
            self.set_owner(make_device("SM-G970U1"), adb(0, stdout="java.lang.IllegalStateException: Trying to set the device owner, but the user is not in the initial setup"))
        self.assertIn("not in the initial setup", str(raised.exception))

    def test_quest_whose_account_stays_stops_after_one_retry(self):
        device = make_device("Quest 3")
        device.force_stop_and_sleep = mock.Mock()
        device.delete_quest_accounts = mock.Mock()
        with self.assertRaises(DeviceSetDeviceOwnerException) as raised:
            self.set_owner(device, adb(255, stderr=ACCOUNTS), adb(255, stderr=ACCOUNTS))
        self.assertIn("has an account signed in", str(raised.exception))
        device.delete_quest_accounts.assert_called_once()

    def test_vive_flow_whose_account_stays_stops_with_htcs_launcher_enabled(self):
        # set_package_enabled is inverted: False runs `pm enable`. The disable after the retry runs only on success.
        device = make_device("VIVE Flow")
        device.set_package_enabled = mock.Mock()
        device.send_keycode_and_sleep = mock.Mock()
        with mock.patch("abxr.device.time.sleep"), self.assertRaises(DeviceSetDeviceOwnerException):
            self.set_owner(device, adb(0, stdout=ACCOUNTS), adb(0, stdout=ACCOUNTS))
        self.assertEqual([mock.call("com.htc.vrs.launcher", False)], device.set_package_enabled.call_args_list)
        device.send_keycode_and_sleep.assert_not_called()

    def test_quest_has_its_accounts_removed_and_tries_again(self):
        device = make_device("Quest 3")
        device.force_stop_and_sleep = mock.Mock()
        device.delete_quest_accounts = mock.Mock()
        run = self.set_owner(device, adb(255, stderr=ACCOUNTS), adb(0, stdout=SUCCESS))
        device.delete_quest_accounts.assert_called_once()
        self.assertEqual(2, run.call_count)

    def test_vive_flow_toggles_its_launcher_and_tries_again(self):
        device = make_device("VIVE Flow")
        device.set_package_enabled = mock.Mock()
        device.send_keycode_and_sleep = mock.Mock()
        with mock.patch("abxr.device.time.sleep"):
            run = self.set_owner(device, adb(255, stderr=ACCOUNTS), adb(0, stdout=SUCCESS))
        self.assertEqual(2, run.call_count)
        self.assertEqual(2, device.set_package_enabled.call_count)

    def test_already_owned_by_the_client_skips_dpm(self):
        device = make_device("SM-G970U1")
        device.device_owner = mock.Mock(return_value="app.xrdm.client/.AdminReceiver")
        run = self.set_owner(device)
        self.assertEqual(0, run.call_count)

    def test_owned_by_another_mdm_stops(self):
        device = make_device("SM-G970U1")
        device.device_owner = mock.Mock(return_value="com.other.mdm/.Admin")
        with self.assertRaises(DeviceSetDeviceOwnerException) as raised:
            self.set_owner(device)
        self.assertIn("managed by com.other.mdm/.Admin", str(raised.exception))


class DpmFailureTest(unittest.TestCase):
    def test_exit_code_or_a_clear_error_without_success(self):
        self.assertTrue(is_dpm_failure(255, ""))
        self.assertTrue(is_dpm_failure(0, "java.lang.IllegalStateException: Trying to set the device owner"))
        self.assertTrue(is_dpm_failure(0, "Error: Unknown admin: ComponentInfo{app.xrdm.client/.AdminReceiver}"))
        self.assertFalse(is_dpm_failure(0, SUCCESS))
        self.assertFalse(is_dpm_failure(0, ""))


class RefusedForAccountsTest(unittest.TestCase):
    def test_matches_only_the_accounts_refusal(self):
        self.assertTrue(is_refused_for_accounts(ACCOUNTS))
        self.assertFalse(is_refused_for_accounts(SUCCESS))
        self.assertFalse(is_refused_for_accounts("Trying to set the device owner, but device owner is already set."))


if __name__ == "__main__":
    unittest.main()
