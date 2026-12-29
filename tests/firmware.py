"""Exercise the compiled sketch with simulated RTC, serial port and power rails."""

import json
import struct
import subprocess
import sys
import unittest
import zlib
from types import SimpleNamespace
from unittest.mock import patch

import pinned
import sleepypid

SIMULATOR = sys.argv[1:]


class Firmware(unittest.TestCase):
    """Each test starts with a blank ATmega328P."""

    def setUp(self):
        self.sim = self.enterContext(
            subprocess.Popen(  # pylint: disable=consider-using-with
                SIMULATOR, stdin=subprocess.PIPE, stdout=subprocess.PIPE
            )
        )
        self.boot()
        self.args = SimpleNamespace(
            port="sim",
            speed=9600,
            timeout=5,
            log="/dev/null",
            prometheus=False,
            deepsleepvoltage=24.1,
            shutdownvoltage=24.3,
            shutdowncurrent=300,
            overrideenabled=1,
            sleepscript="/bin/false",
        )

    def send(self, message):
        """Send an emulator event or UART frame."""
        self.sim.stdin.write(message.encode() + b"\n")
        self.sim.stdin.flush()

    def boot(self):
        """Consume the startup configuration and sensor reports."""
        for line in self.sim.stdout:
            if line.startswith(b"{"):
                self.assertEqual(json.loads(line)["command"], "getconfig")
                self.assertEqual(
                    json.loads(self.sim.stdout.readline())["command"], "sensors"
                )
                return
        self.fail("missing boot reports")

    def query(self, name, **params):
        """Check the serial envelope and return the payload."""
        self.send(json.dumps({"command": name, **params}))
        reply = json.loads(self.sim.stdout.readline())
        self.assertEqual(reply["command"], name)
        self.assertEqual(reply["error"], "")
        return reply

    def connect(self, daemon):
        """Bind a daemon's serial transport to the simulated UART."""
        port = self.enterContext(patch.object(daemon.serial, "Serial")).return_value
        self.enterContext(patch.object(daemon, "get_temp", return_value=40))

        def write(frame):
            self.send(frame.decode().rstrip("\r"))
            port.read.side_effect = iter(bytes([c]) for c in self.sim.stdout.readline())

        port.write.side_effect = write
        daemon.configure_sleepypi(self.args)

    def test_legacy(self):
        """Exercise the single-key daemon across a reboot and lost RTC."""
        self.connect(pinned)
        self.send("reset")
        self.boot()
        cfg = self.query("getconfig")
        self.assertEqual(
            (
                cfg["shutdownVoltage"],
                cfg["startupVoltage"],
                cfg["shutdownRpiCurrent"],
                cfg["snoozeTimeout"],
                cfg["overrideEnabled"],
            ),
            (24.1, 24.3, 300, 120, True),
        )
        for _ in range(12):
            self.send("advance 5000")
        summary, error = pinned.send_command({"command": "sensors"}, self.args)
        self.assertEqual(error, "")
        self.assertTrue(summary["response"]["powerState"])
        self.assertGreater(summary["response"][pinned.MEAN_V], 24.3)
        summary, error = pinned.send_command(
            {"command": "snooze", "duration": 15.0}, self.args
        )
        self.assertEqual(error, "")
        self.assertEqual(summary["response"]["alarmminute"], 15)
        self.send("offline")
        self.send("advance 121000")
        self.assertFalse(self.query("sensors")["powerState"])
        self.send("advance 780000")
        self.assertTrue(self.query("sensors")["powerState"])
        diag = self.query("getdiag")
        self.assertEqual(diag["wakeReason"], 3)
        self.assertEqual(diag["alarmFallbacks"], 1)
        self.assertGreater(diag["rtcErrors"], 0)

    def test_eeprom(self):
        """Load a legacy record and recover from a torn update."""
        payload = struct.pack("<fffH?", 24.1, 24.3, 300, 120, True)
        legacy = struct.pack("<I", zlib.crc32(payload)) + payload
        self.send("eeprom " + legacy.hex())
        self.send("reset")
        self.boot()
        self.assertEqual(self.query("getconfig")["shutdownVoltage"], 24.1)
        self.assertTrue(self.query("getdiag")["configValid"])
        self.query("setconfig", shutdownRpiCurrent=350)
        self.query("setconfig", shutdownRpiCurrent=400)
        self.send("eeprom " + (legacy + b"\0").hex())
        self.send("reset")
        self.boot()
        self.assertEqual(self.query("getconfig")["shutdownRpiCurrent"], 350)

    def test_transactions(self):
        """Verify cancellation, alarm interrupts and RTC polling."""
        self.connect(sleepypid)
        with patch.object(
            sleepypid, "kernel_rtc_bound", return_value=False
        ), patch.object(sleepypid, "call_script", return_value=1) as script:
            self.assertFalse(sleepypid.snooze(self.args, 15))
            script.assert_called_once()
        self.assertFalse(self.query("getlastsnooze")["alarmset"])
        self.query("snooze", duration=15, txid=4294967295)
        self.send('{"command":"cancelsnooze","txid":42}')
        self.assertTrue(json.loads(self.sim.stdout.readline())["error"])
        self.assertTrue(self.query("getlastsnooze")["alarmset"])
        self.send("alarm")
        self.assertEqual(self.query("getdiag")["wakeReason"], 1)
        self.query("snooze", duration=15)
        self.send("clock")
        self.send("advance 5000")
        self.assertEqual(self.query("getdiag")["wakeReason"], 2)

    def test_reject(self):
        """Reject partial or invalid commands without arming."""
        for frame in (
            '{"command":"snoozeX","duration":5}',
            '{"command":"snooze","duration":1440}',
            '{"command":"snooze","duration":5}' + 200 * " ",
            '{"command":"snooze","duration":5}{}',
        ):
            self.send(frame)
            self.assertTrue(json.loads(self.sim.stdout.readline())["error"])
        self.assertFalse(self.query("getlastsnooze")["alarmset"])

    def test_voltage_and_override(self):
        """Keep a depleted pack off through the deadline and debounce the override."""
        self.connect(sleepypid)
        for _ in range(12):
            self.send("advance 5000")
        self.assertTrue(self.query("sensors")["powerState"])
        self.query("snooze", duration=15)
        self.send("low")
        for _ in range(12):
            self.send("advance 5000")
        self.send("advance 900000")
        self.assertFalse(self.query("sensors")["powerState"])
        self.send("button")
        self.send("button")
        self.assertTrue(self.query("sensors")["powerState"])
        self.send("advance 121000")
        self.assertFalse(self.query("sensors")["powerState"])

    def test_time_and_rollover(self):
        """Rearm on clock correction and wake across millis rollover."""
        self.send("advance 4294900000")
        alarm = self.query("snooze", duration=15)
        reply = self.query("settime", unixtime=alarm["unixtime"] + 60)
        self.assertEqual(reply["unixtime"], alarm["unixtime"] + 60)
        self.assertEqual(reply["alarmunixtime"], alarm["alarmunixtime"])
        self.send("advance 900000")
        self.assertEqual(self.query("getdiag")["wakeReason"], 3)

    def test_watchdog(self):
        """Restart the application when its foreground code stalls."""
        self.send("stall")
        self.boot()
        self.assertEqual(self.query("getdiag")["watchdogResets"], 1)


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
