"""Verify that a fingerprint approval serves only the program that asked for it."""

import re
import termios
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_tinytouch_cli import cli
import tinytouch_helper as helper
import tinytouch_runtime

ROOT = Path(__file__).resolve().parents[1]


class Device:
    """The console's approval rules, for firmware with and without tokens."""

    def __init__(self, *, tokens=True, auth_reply="OK AUTH"):
        self.tokens = tokens
        self.auth_reply = auth_reply
        self.token = None
        self.window = False
        self.piv_presence = False
        self.received = []
        self.replies = deque()

    def write(self, data):
        line = data.decode("ascii").strip()
        self.received.append(line)
        self.replies.append((self.reply(line) + "\n").encode("ascii"))
        return len(data)

    def readline(self):
        return self.replies.popleft() if self.replies else b""

    def reply(self, line):
        carries_token = False
        if line.startswith("@"):
            if not self.tokens:
                return "ERR COMMAND"
            prefix, line = line.split(" ", 1)
            carries_token = self.token is not None and prefix[1:] == self.token
        if line == "AUTH" or (self.tokens and line.startswith("AUTH ")):
            parts = line.split()
            if len(parts) > 1 and not re.fullmatch(r"[0-9a-f]{32}", parts[1]):
                return "ERR AUTH token"
            if self.auth_reply.startswith("OK"):
                self.window = True
                self.token = parts[1] if len(parts) > 1 else None
                self.piv_presence = len(parts) != 2
            return self.auth_reply
        if line == "STATUS":
            return "OK STATUS protocol=6" + (" auth_tokens=1" if self.tokens else "")
        if line.startswith(("SET ", "OTA BEGIN ", "RESET FACTORY")):
            if not self.window or (self.token is not None and not carries_token):
                return "ERR LOCKED run=AUTH"
            return "OK " + " ".join(line.split()[:2])
        return "ERR COMMAND"


class ApprovalTokenTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(cli, "_auth_token", None))
        self.enterContext(mock.patch.object(cli, "chime"))
        self.enterContext(mock.patch.object(cli, "say"))

    def test_protected_commands_carry_the_token_of_the_approval(self):
        device = Device()
        cli.exchange_serial(device, "AUTH", timeout=1)
        token = device.token
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertFalse(device.piv_presence)
        self.assertEqual(cli.exchange_serial(device, "SET MODE HID", timeout=1), ["OK SET MODE"])
        self.assertEqual(device.received[-1], f"@{token} SET MODE HID")
        self.assertEqual(device.reply("SET MODE HID"), "ERR LOCKED run=AUTH")
        self.assertEqual(device.reply("@" + "0" * 32 + " SET MODE HID"), "ERR LOCKED run=AUTH")

    def test_each_approval_uses_a_new_token(self):
        device = Device()
        cli.exchange_serial(device, "AUTH", timeout=1)
        first = device.token
        cli.exchange_serial(device, "AUTH", timeout=1)
        self.assertNotEqual(device.token, first)
        cli.exchange_serial(device, "SET MODE PIV", timeout=1)
        self.assertEqual(device.received[-1], f"@{device.token} SET MODE PIV")

    def test_only_pairing_asks_for_smart_card_key_use(self):
        device = Device()
        with mock.patch.object(cli, "serial_command", side_effect=lambda port, command, **options:
                               cli.exchange_serial(device, command, timeout=1)):
            cli.unlock("TT")
            self.assertFalse(device.piv_presence)
            cli.unlock("TT", piv=True)
        self.assertTrue(device.piv_presence)
        self.assertEqual(device.received[-1], f"AUTH {device.token} PIV")

    def test_firmware_update_start_carries_the_token(self):
        device = Device()
        cli.exchange_serial(device, "AUTH", timeout=1)
        cli.serial_exchange(device, "OTA BEGIN " + "a" * 32 + " 4 " + "b" * 64)
        self.assertTrue(device.received[-1].startswith(f"@{device.token} OTA BEGIN "))

    def test_older_firmware_gets_the_plain_request(self):
        device = Device(tokens=False)
        self.assertEqual(cli.exchange_serial(device, "AUTH PIV", timeout=1), ["OK AUTH"])
        self.assertEqual(device.received[-2:], ["STATUS", "AUTH"])
        self.assertTrue(device.piv_presence)
        cli.exchange_serial(device, "SET MODE HID", timeout=1)
        self.assertEqual(device.received[-1], "SET MODE HID")

    def test_garbled_request_does_not_fall_back_to_the_plain_one(self):
        for status in ("OK STATUS protocol=6 auth_tokens=1", "ERR COMMAND"):
            with self.subTest(status=status):
                device = Device()
                replies = {"STATUS": status}
                device.reply = lambda line: replies.get(line, "ERR COMMAND")
                with self.assertRaises(cli.ToolError):
                    cli.exchange_serial(device, "AUTH PIV", timeout=1)
                self.assertNotIn("AUTH", device.received)
                self.assertIsNone(cli._auth_token)

    def test_firmware_says_that_it_knows_tokens(self):
        console = (ROOT / "firmware/tiny_touch_unified/main/config_console.c").read_text()
        status = console[console.index("static void status(void)"):console.index("static void set_mode")]
        self.assertIn("auth_tokens=1", status)

    def test_token_is_dropped_for_a_device_that_does_not_know_tokens(self):
        cli.exchange_serial(Device(), "AUTH", timeout=1)
        older = Device(tokens=False)
        self.assertEqual(cli.exchange_serial(older, "STATUS", timeout=1), ["OK STATUS protocol=6"])
        self.assertEqual(len(older.received), 2)
        cli.exchange_serial(older, "STATUS", timeout=1)
        self.assertEqual(older.received[-1], "STATUS")
        self.assertEqual(len(older.received), 3)

    def test_failed_approval_leaves_no_token(self):
        device = Device()
        cli.exchange_serial(device, "AUTH", timeout=1)
        device.auth_reply = "ERR AUTH no_match"
        with self.assertRaisesRegex(cli.ToolError, "No enrolled fingerprint matched"):
            cli.exchange_serial(device, "AUTH", timeout=1)
        cli.exchange_serial(device, "STATUS", timeout=1)
        self.assertEqual(device.received[-1], "STATUS")

    def test_throttled_approval_says_how_long_to_wait(self):
        device = Device(auth_reply="ERR AUTH throttled wait=30")
        with self.assertRaisesRegex(cli.ToolError, "Wait 30 seconds, or unplug and reconnect"):
            cli.exchange_serial(device, "AUTH", timeout=1)


class ResetOnlyDeviceTests(unittest.TestCase):
    def test_device_without_fingerprints_reports_reset_as_the_way_out(self):
        device = Device(auth_reply="ERR AUTH reset_required")
        with mock.patch.object(cli, "_auth_token", None):
            with self.assertRaisesRegex(cli.ResetRequiredError, "tinytouch factory-reset"):
                cli.exchange_serial(device, "AUTH", timeout=1)

    def test_factory_reset_continues_when_no_fingerprint_can_approve(self):
        args = SimpleNamespace(port="TT")
        with (
            mock.patch.object(cli, "choose_port", return_value="TT"),
            mock.patch.object(cli, "foreground_session"),
            mock.patch.object(cli, "status", side_effect=[
                {"firmware": "0.1.36", "protocol": "6", "fingerprints": "0"},
                {"fingerprints": "0", "hosts": "0", "piv": "unconfigured"},
            ]),
            mock.patch.object(cli, "ask", return_value="y"),
            mock.patch.object(cli, "device_account", return_value="TT-1234"),
            mock.patch.object(cli, "paired_piv_identities", return_value=[]),
            mock.patch.object(cli, "unlock", side_effect=cli.ResetRequiredError("reset")),
            mock.patch.object(cli, "serial_command") as reset,
            mock.patch.object(cli, "remove_helper") as remove,
            mock.patch.object(cli, "keychain_delete") as credentials,
            mock.patch.object(cli, "say"),
        ):
            cli.command_factory_reset(args)
        reset.assert_called_once_with("TT", "RESET FACTORY", timeout=15)
        remove.assert_called_once()
        self.assertEqual(credentials.call_count, 2)


class OnlyFingerTests(unittest.TestCase):
    def test_only_finger_needs_stored_views_and_no_other_finger(self):
        self.assertTrue(cli.is_only_finger({1: 4}, 1))
        self.assertTrue(cli.is_only_finger({1: 2, 3: -1}, 1))
        self.assertFalse(cli.is_only_finger({1: 4, 2: 1}, 1))
        self.assertFalse(cli.is_only_finger({1: 4}, 2))
        self.assertFalse(cli.is_only_finger({1: -1}, 1))
        self.assertFalse(cli.is_only_finger({}, 1))

    def run_with_inventory(self, groups, action):
        with (
            mock.patch.object(cli, "choose_port", return_value="TT"),
            mock.patch.object(cli, "foreground_session"),
            mock.patch.object(cli, "status", return_value={"firmware": "0.1.36", "protocol": "6"}),
            mock.patch.object(cli, "finger_inventory", return_value=(groups, 9)),
            mock.patch.object(cli, "ask", return_value="y"),
            mock.patch.object(cli, "say"),
            mock.patch.object(cli, "unlock") as unlock,
            mock.patch.object(cli, "serial_command") as command,
        ):
            with self.assertRaisesRegex(cli.ToolError, "only enrolled finger"):
                action()
        unlock.assert_not_called()
        command.assert_not_called()

    def test_last_finger_is_not_deleted(self):
        self.run_with_inventory({1: 4}, lambda: cli.command_delete(SimpleNamespace(port="TT", finger=1)))

    def test_last_finger_is_not_replaced(self):
        self.run_with_inventory({1: 4}, lambda: cli.enroll_finger("TT", {}, 1, replace=True))

    def test_device_refusal_is_explained(self):
        self.assertIn("only enrolled finger", cli.human_error("ERR FINGER last_finger"))


class SerialPortClaimTests(unittest.TestCase):
    def test_port_is_claimed_for_exclusive_use(self):
        with mock.patch.object(tinytouch_runtime.fcntl, "ioctl") as ioctl:
            tinytouch_runtime.claim_serial_port(SimpleNamespace(fileno=lambda: 7))
        ioctl.assert_called_once_with(7, termios.TIOCEXCL)

    def test_cli_and_helper_claim_the_port_they_open(self):
        opened = mock.Mock()
        with (
            mock.patch("serial.Serial", return_value=opened),
            mock.patch.object(helper, "claim_serial_port") as claim,
        ):
            self.assertIs(helper.open_serial("/dev/cu.usbmodemTT"), opened)
        claim.assert_called_once_with(opened)
        self.assertIn("claim_serial_port(device)", (ROOT / "macos/cli.py").read_text())

    def test_objects_without_a_descriptor_are_left_alone(self):
        tinytouch_runtime.claim_serial_port(object())
        tinytouch_runtime.claim_serial_port(mock.Mock())


if __name__ == "__main__":
    unittest.main()
