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

    def reject_index(self, command, index):
        """Require missing history to be reported explicitly."""
        self.send(json.dumps({"command": command, "index": index}))
        self.assertTrue(json.loads(self.sim.stdout.readline())["error"])

    def test_boot_history(self):
        """Start with a single boot record and no saved voltage buckets."""
        boot = self.query("gethistory")
        self.assertEqual(boot["kind"], "boot")
        self.assertEqual(boot["seq"], 1)
        self.assertEqual(boot["capacity"], 16)
        self.assertEqual(boot["unixtime"], 1767225600)
        self.assertEqual(boot["seconds"], 0)
        self.reject_index("gethistory", 1)
        self.reject_index("gethistory", -1)
        self.reject_index("getvoltage", 0)

    def test_power_history(self):
        """Associate off-voltage buckets with rail transitions through an RTC outage."""
        for _ in range(12):
            self.send("advance 5000")
        high = self.query("sensors")["supplyVoltage"] * 1000
        self.query("snooze", duration=90)
        self.assertEqual(self.query("gethistory")["kind"], "on")
        self.send("advance 90000")
        self.assertFalse(self.query("sensors")["powerState"])
        off = self.query("gethistory")
        self.assertEqual((off["kind"], off["seq"]), ("off", 3))
        self.assertGreaterEqual(off["seconds"], 90)
        self.reject_index("getvoltage", 0)

        for _ in range(2):
            self.send("advance 5000")
        self.send("low")
        self.send("advance 5000")
        low = self.query("sensors")["supplyVoltage"] * 1000
        self.assertLess(low, high)
        self.send("advance 3585000")
        hour = self.query("getvoltage")
        self.assertEqual(hour["seq"], off["seq"])
        self.assertEqual(hour["capacity"], 24)
        self.assertEqual(hour["seconds"], 3600)
        self.assertEqual(hour["samples"], 3)
        self.assertAlmostEqual(hour["minMv"], low, delta=1)
        self.assertAlmostEqual(hour["maxMv"], high, delta=1)
        self.assertAlmostEqual(hour["meanMv"], (high * 2 + low) / 3, delta=1)
        self.send("offline")
        self.send("advance 5000")
        self.send("alarm")
        self.assertTrue(self.query("sensors")["powerState"])
        partial = self.query("getvoltage")
        self.assertEqual(partial["seq"], off["seq"])
        self.assertEqual(partial["samples"], 2)
        self.assertGreaterEqual(partial["seconds"], 5)
        for key in ("minMv", "meanMv", "maxMv"):
            self.assertAlmostEqual(partial[key], low, delta=1)
        self.assertEqual(self.query("getvoltage", index=1)["samples"], 3)
        self.reject_index("getvoltage", 2)
        self.reject_index("getvoltage", -1)
        on = self.query("gethistory")
        self.assertEqual(on["kind"], "on")
        self.assertEqual(on["unixtime"], 0)
        self.assertEqual(on["seq"], off["seq"] + 1)
        self.assertGreaterEqual(on["seconds"], 3605)
        self.assertEqual(self.query("gethistory", index=1)["kind"], "off")
        self.send("check-eeprom")
        self.check_daemon_history(on, off)
        self.send("reset")
        self.boot()
        self.assertEqual(self.query("gethistory")["seq"], 1)
        self.reject_index("gethistory", 1)
        self.reject_index("getvoltage", 0)

    def check_daemon_history(self, on, off):
        """Read the completed cycle through the daemon serial transport."""
        self.connect(sleepypid)
        metrics = sleepypid.history_metrics(self.args)
        self.assertEqual(metrics["last_off_seconds"], on["seconds"])
        self.assertEqual(metrics["last_on_seconds"], off["seconds"])
        self.assertEqual(metrics["off_voltage_samples"], 5)

    def test_voltage_wrap(self):
        """Keep the latest day of completed off hours until the next shutdown."""
        self.connect(sleepypid)
        self.send("low")
        self.send("advance 5000")
        for _ in range(25):
            self.send("advance 3600000")
        newest = self.query("getvoltage")
        self.assertEqual(newest["count"], 24)
        self.assertEqual(newest["offsetSeconds"], 24 * 3600)
        self.assertEqual(newest["samples"], 1)
        self.assertEqual(self.query("getvoltage", index=23)["offsetSeconds"], 3600)
        self.reject_index("getvoltage", 24)
        self.send("button")
        self.assertEqual(self.query("getvoltage")["offsetSeconds"], 25 * 3600)
        self.send("advance 1000")
        self.send("button")
        self.reject_index("getvoltage", 0)

    def test_history_wrap(self):
        """The oldest retained transition follows the newest across ring wrap."""
        start = self.query("gethistory")
        capacity = start["capacity"]
        self.assertEqual(capacity, 16)
        for _ in range(capacity + 1):
            self.send("button")
            self.send("advance 1000")
        self.assertEqual(self.query("gethistory")["seq"], start["seq"] + capacity + 1)
        self.assertEqual(
            self.query("gethistory", index=capacity - 1)["seq"], start["seq"] + 2
        )
        self.reject_index("gethistory", capacity)
        self.send("check-eeprom")
        self.assertEqual(self.query("gethistory")["kind"], "on")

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
