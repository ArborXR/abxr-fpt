#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

import argparse
import os
import shutil
import tempfile
import time

from pathlib import Path

from abxr.configuration_package import AbxrClientApk, AbxrLauncherApk, ConfigurationPackage
from abxr.device import Device, \
                        DeviceInstallException, \
                        DeviceUninstallException, \
                        DeviceConfigureException, \
                        DeviceSetDeviceOwnerException, \
                        DeviceGrantPermissionException, \
                        DeviceClientDowngradeException, \
                        DeviceWipeClientException, \
                        DeviceEnrollException, \
                        ENROLL_TIMEOUT_SECONDS
from abxr.client_setup import SetupProgress, clean_up_after_failure, prepare_client
from abxr.device_policy import is_older_firmware
from abxr.disk_space import NotEnoughSpaceError, check_headset_space, computer_space_message, format_size, headset_space_needed, temp_space_plan
from abxr.display import display
from abxr.enrollment_file import EnrollmentFileError, load_enrollment_file
from abxr.version import version
from abxr.station import Station, list_adb_devices


ASSETS_PATH = os.environ.get("ABXR_ASSETS_PATH", Path.home() / "abxr")
CONFIG_PACKAGE_PATH = ASSETS_PATH / Path("configuration-packages")
CLIENT_OVERRIDE_PATH = ASSETS_PATH / Path("client")

POLL_SECONDS = 2
# How long --once keeps retrying when adb doesn't answer before it gives up.
ONCE_ADB_WAIT_SECONDS = 60
# How long --once waits for a headset to show up before deciding none is connected.
ONCE_SETTLE_SECONDS = 10


def complete_setup(device):
    """The Device Setup App's CompleteSetup: sleep and Guardian come back on in provision_device's `finally`; a VIVE
    Flow on firmware older than 1.98.8888.01 reboots, so the Holoride app doesn't auto-launch after setup."""
    if device.is_vive_flow() and is_older_firmware(device.vive_flow_firmware_version(), "1.98.8888.01"):
        device.reboot()


def get_client_apk_override(args):
    if args.client:
        return AbxrClientApk(Path(args.client))

    for f in CLIENT_OVERRIDE_PATH.glob("*.apk"):
        return AbxrClientApk(f)

    return None


XRDM1_UNSUPPORTED = "XRDM 1 configuration packages are no longer supported. Build a new package in the ArborXR portal."


def load_configuration_package(path):
    package = ConfigurationPackage(path)
    if not package.is_xrdm2:
        raise Exception(f"{path}: {XRDM1_UNSUPPORTED}")
    return package


def get_configuration_packages(args):
    packages = []
    models = []

    if args.config_package:
        try:
            packages.append(load_configuration_package(args.config_package))
        except Exception as e:
            print(f"Error loading configuration package: {e}")
    else:
        for f in CONFIG_PACKAGE_PATH.glob("*.zip"):
            try:
                package = load_configuration_package(f)
                if package.model_name() in models:
                    print(f"Duplicate configuration package detected for {package.model_name()} at {package.path}")
                    print("Automatic device package selection is unavailable.")
                    return []

                print(f"Configuration package for {package.model_name()}, {package.path.name}, created: {package.created_at()}")
                packages.append(package)
                models.append(package.model_name())
            except Exception as e:
                print(f"Error loading configuration package: {e}")
                continue

    return packages


def get_configuration_package_for_device(device, packages):
    print(f"Finding configuration package for device: {device.model_name}")

    for package in packages:
        if package.model_name() == device.model_name:
            return package
        elif package.model_name() == device.model_name.replace("-", " "):
            return package
        elif device.model_name in package.model_names():
            return package
        
    return None


# (exception, message for the log, short reason for the FPD display)
FAILURE_MESSAGES = [
    (DeviceWipeClientException, "Failed to wipe client", "Wipe failed"),
    (DeviceUninstallException, "Failed to uninstall apk", "Uninstall failed"),
    (DeviceClientDowngradeException, "Headset client is newer. Remove the /client override or --force-upgrade.", "Client is newer"),
    (DeviceInstallException, "Failed to install apk", "Install failed"),
    (DeviceGrantPermissionException, "Failed to grant client permissions", "Permission failed"),
    (DeviceSetDeviceOwnerException, "Failed to set device owner", "Owner failed"),
    (DeviceConfigureException, "Failed to configure device", "Configure failed"),
    (DeviceEnrollException, "Failed to enroll", "Enroll failed"),
]


def headset_content_size(package, args):
    """Bytes this run will put on a headset: the package's content, the launcher and, unless --package-only, the
    client."""
    size = package.content_size() + package.entry_size(package.launcher_apk)
    if not args.package_only:
        size += package.entry_size(package.client_apk)
    return size


def check_headset_free_space(device, content_bytes, args, log, what="this package"):
    """Before anything on the headset changes: stop when its storage can't hold what this run puts on it."""
    if args.skip_space_check:
        return
    free = device.free_space_bytes()
    if free is None:
        log("Couldn't read the headset's free space; carrying on without the check.")
        return
    log(f"Headset has {format_size(free)} free; {what} needs {format_size(headset_space_needed(content_bytes))}.")
    check_headset_space(free, content_bytes)


def failure_result(error, log):
    """(False, short reason for the FPD display) for a failed headset, after logging what went wrong."""
    if isinstance(error, NotEnoughSpaceError):
        log(str(error))
        return False, error.short
    message, reason = next(((text, short) for kind, text, short in FAILURE_MESSAGES if isinstance(error, kind)), ("Unhandled error", "Error"))
    log(f"{message}: {error}")
    return False, reason


def finish_headset(device, timer, log, restore_quest=True):
    """After every headset, whatever happened: Quest sleep and Guardian back on (unless restore_quest is False: this
    run never turned them off), and how long it took."""
    try:
        if restore_quest and device.is_quest():
            device.set_quest_sleep_enabled(True)
            device.set_quest_guardian_enabled(True)
    except Exception as e:
        log(f"Couldn't turn sleep and Guardian back on: {e}")

    elapsed = int(time.time() - timer)
    log(f"Finished in {elapsed // 60}m {elapsed % 60}s")


def get_enrollment_inputs(args):
    """The enrollment file and the client APK for --enrollment-file, or exit 1 saying what's wrong. Both are checked
    before any headset is touched. There's no package to take the client from, so a client APK is required."""
    try:
        enrollment = load_enrollment_file(args.enrollment_file)
    except EnrollmentFileError as e:
        print(f"Error: {e}")
        display.write(["Bad enrollment file"])
        exit(1)

    try:
        client_apk = get_client_apk_override(args)
    except Exception as e:
        print(f"Error loading the client APK: {e}")
        display.write(["Client APK not found"])
        exit(1)
    if client_apk is None:
        print(f"Error: enrolling with an enrollment file needs the ArborXR client APK. Pass --client, or put the APK in {CLIENT_OVERRIDE_PATH}.")
        display.write(["No client APK"])
        exit(1)

    return enrollment, client_apk


def enroll_device(device, enrollment, client_apk, args, log):
    """Enroll one headset from an enrollment file: install the client, make it the device owner and have it enroll
    with the file's token, then wait until it reports that it enrolled. Nothing else is loaded. Returns (ok, short
    failure reason), like provision_device."""
    timer = time.time()
    quest_paused = False
    try:
        log(f"Using ArborXR client APK {client_apk.path} (version {client_apk.version})")
        check_headset_free_space(device, client_apk.path.stat().st_size, args, log, what="the client")

        # HMS headsets move groups with a configuration package (README: Meta Quest with HMS); enrolling them from a
        # file isn't tested. Refuse before anything on the headset changes.
        is_hms = device.is_hms()
        if is_hms:
            raise DeviceEnrollException(f"{device} is enrolled through Meta Horizon managed services (HMS). Provision it with a configuration package instead of an enrollment file.")
        if is_hms is None:
            log("Couldn't tell whether this headset is enrolled through HMS.")

        # The same client setup as a package, without a launcher. On a failure, clean up like the Device Setup App.
        progress = SetupProgress()
        try:
            if device.is_quest():
                progress.step = "disabling-sleep"
                quest_paused = True
                device.set_quest_sleep_enabled(False)
                device.set_quest_guardian_enabled(False)

            prepare_client(device, client_apk, None, operator_chose_client=True, progress=progress)
        except DeviceClientDowngradeException:
            # Refused before the client changed.
            raise
        except Exception:
            if progress.should_clean_up():
                clean_up_after_failure(device, has_launcher=False)
            raise

        # Like a package's hand-off, no cleanup if enrolling fails: the client keeps trying, and a re-run wipes it and
        # enrolls again.
        device.enroll(enrollment, timeout_seconds=args.enroll_timeout)
        complete_setup(device)

        log("Provisioned.")
        return True, None

    except Exception as e:
        return failure_result(e, log)

    finally:
        # A headset refused before setup started leaves as it came.
        finish_headset(device, timer, log, restore_quest=quest_paused)


def check_computer_space(packages, args):
    """At startup: fit the number of headsets run at once to this computer's temp folder, and refuse to start when
    not even one fits. Each running headset holds the client and launcher, and one item of the package at a time.
    The FPD runs with no flags, so it lowers --max-parallel itself rather than asking for it."""
    temp_dir = tempfile.gettempdir()
    free = shutil.disk_usage(temp_dir).free
    for package in packages:
        per_headset = package.largest_item_size() + package.client_and_launcher_size()
        enough, fits = temp_space_plan(free, per_headset, args.max_parallel)
        if enough:
            continue
        for line in computer_space_message(package.path.name, free, per_headset, args.max_parallel, temp_dir):
            print(line)
        if not fits:
            display.write(["Not enough space", "on this computer"])
            exit(1)
        args.max_parallel = fits
        display.write(["Low PC disk space", f"{fits} at a time"], wait=5)


def provision_device(device, package, args, log):
    """Provision one headset with one package. Returns (ok, short failure reason). Each call runs on its own thread
    and opens its own handle on the package zip, so several headsets can be provisioned at once."""
    timer = time.time()
    package_path, package = package.path, None

    try:
        package = ConfigurationPackage(package_path)
        with tempfile.TemporaryDirectory() as tempdir:
            # Resolve inputs before touching the headset: a bad --client path or package fails here, with no
            # cleanup, as in the Device Setup App.
            launcher_apk_path = package.extract_item(package.launcher_apk, tempdir) if package.launcher_apk else None
            if not args.package_only:
                client_override = get_client_apk_override(args)
                client_apk = client_override or package.extract_client_apk_from_zip(tempdir)
                operator_chose_client = client_override is not None or args.force_upgrade
                log(f"Using ArborXR client APK {client_apk.path} (version {client_apk.version})")

            check_headset_free_space(device, headset_content_size(package, args), args, log)

            # The Device Setup App's setup steps (InstallDependencies). On a failure, clean up like it does.
            progress = SetupProgress()
            try:
                if not args.package_only:
                    if device.is_quest():
                        progress.step = "disabling-sleep"
                        device.set_quest_sleep_enabled(False)
                        device.set_quest_guardian_enabled(False)

                    is_hms = device.is_hms()
                    if is_hms:
                        log("Enrolled through Meta Horizon managed services (HMS).")
                    elif is_hms is None:
                        log("Couldn't tell whether this headset is enrolled through HMS.")

                    prepare_client(device, client_apk, launcher_apk_path, operator_chose_client=operator_chose_client, progress=progress)
                elif launcher_apk_path:
                    if device.is_packaged_installed(AbxrLauncherApk.PACKAGE_NAME):
                        device.uninstall_apk(AbxrLauncherApk.PACKAGE_NAME)
                    device.install_apk(launcher_apk_path)

                progress.step = "installing-content"
                device.push_content(package)
            except DeviceClientDowngradeException:
                # Refused before the client changed; the launcher was put back.
                raise
            except Exception:
                if not args.package_only and progress.should_clean_up():
                    clean_up_after_failure(device, has_launcher=launcher_apk_path is not None)
                raise

            # BootstrapFromPackage, then CompleteSetup. Like the Device Setup App, no cleanup if these fail.
            device.hand_off_settings(package)
            complete_setup(device)

        log("Provisioned.")
        return True, None

    except Exception as e:
        return failure_result(e, log)

    finally:
        if package is not None:
            package.close()
        finish_headset(device, timer, log)


def provision(args):
    print("ArborXR Field Provisioning Tools")
    print(f"Version: {version}")
    display.write(["ArborXR", "Field Provisioning", f"Version: {version}"], wait=5)

    def load_device(serial, log):
        # Right after a headset appears, getprop can still come back empty. Give it a few seconds before failing.
        for _ in range(5):
            device = Device(serial)
            if device.model_name:
                return device
            time.sleep(1)
        log("adb didn't report the headset's model. Replug it.")
        return None

    if args.enrollment_file:
        # Every headset plugged in gets the same enrollment, whatever its model.
        enrollment, client_apk = get_enrollment_inputs(args)
        print(f"Enrollment file {enrollment.describe()}")

        def run(serial, log):
            device = load_device(serial, log)
            if device is None:
                return False, "No model"
            return enroll_device(device, enrollment, client_apk, args, log)
    else:
        packages = get_configuration_packages(args)
        if len(packages) == 0:
            print("No configuration packages found.")
            display.write("No configuration packages found.")
            if args.once:
                exit(1)

        check_computer_space(packages, args)

        def run(serial, log):
            device = load_device(serial, log)
            if device is None:
                return False, "No model"

            package = get_configuration_package_for_device(device, packages)
            if package is None:
                log(f"No configuration package for device model {device.model_name}.")
                return False, "No package"
            log(f"Using configuration package {package.path.name}")
            return provision_device(device, package, args, log)

    station = Station(run, max_parallel=args.max_parallel, only_serial=args.device_serial)
    print(f"Provisioning up to {args.max_parallel} headsets at a time. " + ("Press Ctrl+C to stop." if not args.once else ""))

    adb_failing_since = None
    started_at = time.monotonic()
    try:
        while True:
            devices = list_adb_devices()
            if devices is None:
                if adb_failing_since is None:
                    print("adb didn't answer. Retrying; headsets that are done stay done.")
                    adb_failing_since = time.monotonic()
                if args.once and not station.running_count() and time.monotonic() - adb_failing_since >= ONCE_ADB_WAIT_SECONDS:
                    print(f"adb didn't answer for {ONCE_ADB_WAIT_SECONDS} seconds. Check that adb works (adb devices).")
                    exit(1)
            else:
                adb_failing_since = None
            station.update(devices)
            display.write(station.display_lines())
            # --once decides only on an answer from adb: a failed poll isn't "nothing connected". With nothing
            # provisioned yet, give adb a few seconds to list headsets that were just plugged in.
            settled = station.finished_count() or time.monotonic() - started_at >= ONCE_SETTLE_SECONDS
            if args.once and devices is not None and station.is_idle() and settled:
                if not station.finished_count():
                    print(f"Headset {args.device_serial} isn't connected and ready." if args.device_serial else "No headset was connected and ready.")
                print(station.summary())
                exit(0 if station.all_succeeded() else 1)
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        station.stop()
        running = station.running_count()
        if running:
            print(f"Stopping: waiting for {running} running headset(s) to finish. Press Ctrl+C again to quit now.")
            try:
                while station.running_count():
                    time.sleep(1)
            except KeyboardInterrupt:
                print("Quitting now. Headsets that were still running aren't finished, and sleep and Guardian may still be off on them: re-run them.")
        print(station.summary())
        exit(130)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="ArborXR Field Provisioning Tools")
    parser.add_argument("-p", "--config-package", help="Path to configuration packages", type=str)
    parser.add_argument("-e", "--enrollment-file", help="Enroll with this enrollment file from the ArborXR portal instead of a configuration package: only the client, no apps or files. Needs --client.", type=str)
    parser.add_argument("--enroll-timeout", help=f"With --enrollment-file: seconds to wait for each headset to enroll (default {ENROLL_TIMEOUT_SECONDS})", type=int, default=ENROLL_TIMEOUT_SECONDS)
    parser.add_argument("-o", "--package-only", help="Only install configuration package do not provision", action="store_true")
    parser.add_argument("-c", "--client", help="Path to client APK for override", type=str)
    parser.add_argument("-s", "--device-serial", help="Serial number of device to provision (implies --once)", type=str)
    parser.add_argument("-f", "--force-upgrade", help="Force client install even if already installed", action="store_true")
    parser.add_argument("-l", "--list-connected-devices", help="List connected devices", action="store_true")
    parser.add_argument("-n", "--max-parallel", help="How many headsets to provision at once (default 8)", type=int, default=8)
    parser.add_argument("--once", help="Provision the headsets connected now, then exit", action="store_true")
    parser.add_argument("--skip-space-check", help="Don't check the headset's free space (e.g. when re-provisioning a headset that already has this content)", action="store_true")
    args = parser.parse_args(argv)

    if args.device_serial:
        args.once = True
    if args.max_parallel < 1:
        parser.error("--max-parallel must be at least 1")
    if args.enrollment_file:
        if args.config_package:
            parser.error("--enrollment-file and --config-package can't be used together")
        if args.package_only:
            parser.error("--enrollment-file and --package-only can't be used together: an enrollment file has no package")
    if args.enroll_timeout < 1:
        parser.error("--enroll-timeout must be at least 1")
    return parser, args


def main():
    parser, args = parse_args()

    # An enrollment file and its --client are given on the command line, so they don't need the assets folder.
    if not args.enrollment_file and not Path(ASSETS_PATH).exists():
        parser.print_usage()
        print(f"Error: ABXR_ASSETS_PATH is not set to a valid path: {ASSETS_PATH}")
        exit(1)

    if args.list_connected_devices:
        devices = list_adb_devices()
        if devices is None:
            print("adb didn't answer.")
            exit(1)
        for serial, state in devices:
            if state == "device" and (not args.device_serial or serial == args.device_serial):
                print(serial)
        exit(0)

    provision(args)


if __name__ == "__main__":
    main()
