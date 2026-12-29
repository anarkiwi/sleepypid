# RTC ownership

The SleepyPi 2 hat's PCF8523 RTC is the Pi's wake source: on `snooze` the
firmware sets an RTC alarm, cuts the Pi's power, and restores it when the alarm
interrupt fires. The firmware must be the RTC's only owner.

## Why the kernel driver must not be bound

The RTC sits on an I2C bus shared by two masters, the Pi and the hat's ATmega.
If Linux binds `rtc-pcf8523`, every RTC write (`hwclock -w`, `hwclock
--systohc`, or the kernel's NTP 11-minute sync, e.g. chrony `rtcsync`) goes
through `rtc_set_time()`. After setting the time the RTC core reprograms the
alarm from its own timerqueue, which is empty because the kernel never set the
firmware's alarm, so the driver clears the chip's alarm interrupt enable. The
firmware's wake alarm is cancelled and the Pi does not power back on.

## Host setup

- Remove `dtoverlay=i2c-rtc,pcf8523` from `/boot/firmware/config.txt` (or
  `/boot/config.txt` on older images) and reboot. `ls /sys/class/rtc` must not
  list a device whose `name` contains `pcf8523`.
- Don't let anything write an RTC: `apt purge fake-hwclock`, and don't use
  `hwclock`, the `/lib/udev/hwclock-set` udev rule, or `hwclock.sh`.
- Don't enable chrony's `rtcsync` (or any 11-minute-mode RTC sync).
- Install `sleepypid.service`, which runs `Before=time-sync.target` so the
  clock is restored from the hat before NTP-dependent units start.

## What the daemon does

`sleepypid` syncs time over serial with the firmware's `gettime` and `settime`
commands, once at start and then every `--rtc-sync-interval-mins` (default
60). Disable it with `--no-rtc-sync`.

- **NTP synchronized** (`timedatectl show -p NTPSynchronized` is `yes` or `chronyc -n waitsync 1` succeeds): the
  system clock is the reference. If the RTC is off by more than
  `--rtc-max-drift` seconds (default 2) it is set with `settime`.
- **Not synchronized** (typically at boot, before the network is up): the
  system clock is stepped forward to the RTC time if the RTC is running, its
  time is plausible, and it is ahead by more than `--rtc-max-drift`. The clock
  is never stepped backwards: systemd-timesyncd's saved clock only moves
  forward, so an RTC behind it is the one that is wrong. Stepping needs
  `CAP_SYS_TIME`.
- While the kernel driver is bound the daemon warns, skips RTC writes and suppresses scheduled shutdown.

Each sync is logged and exported to Prometheus:

| Metric | Meaning |
| --- | --- |
| `sleepypi_rtc_sync_ok` | `1` if `gettime` succeeded |
| `sleepypi_rtc_offset_seconds` | RTC time minus system time |
| `sleepypi_ntp_synced` | `1` if the system clock was NTP synchronized |
| `sleepypi_rtc_set` | `1` if the RTC was set from the system clock |
| `sleepypi_clock_stepped` | `1` if the system clock was stepped to the RTC |
| `sleepypi_rtc_kernel_driver` | `1` if the kernel `pcf8523` driver is bound |

A failed `gettime` clears `rtc_sync_ok`. Check `rtc_sync_timestamp_seconds` for stale readings. The firmware diagnostics query runs independently.

## What the firmware does

From firmware 1.0.5, `settime` re-arms any pending alarm against the new time.
A snooze also keeps a `millis()` deadline and checks whether the RTC has passed
the alarm time, so the Pi is woken even if the alarm interrupt is lost.

## Firmware 1.1.0

The hat checks the programmed alarm registers before accepting a snooze.
The PCF8523 alarm matches whole minutes, so it may precede the requested
deadline by up to 59 seconds. The hat checks elapsed milliseconds on every
loop and polls the RTC every five seconds. Battery restart voltage still
gates power restoration. Wire transactions have a timeout. A Timer1 overflow
restarts a stalled foreground loop when interrupts are working. This restart
cycles the Pi through startup and discards the in-memory snooze.

The optional positive 32-bit `txid` identifies a snooze. On a lost reply,
`getlastsnooze` supplies the transaction, start time and alarm time.
`cancelsnooze` requires the same ID. Legacy clients can omit the ID.
Configuration writes alternate between two CRC-checked records. The original
EEPROM record remains available to older firmware, so check thresholds after
a downgrade. A legacy single cutoff above the current restart voltage is held
for the immediately following restart setting for up to five seconds.

The daemon queries `getdiag` at RTC sync. Metric names below omit the
configured prefix.

| Metric | Meaning |
|---|---|
| `firmware_info`, `firmware_diag_ok` | Version label and successful diagnostics query |
| `rtc_battery_low`, `rtc_running` | RTC battery and oscillator status |
| `last_wake_reason` | 0 unknown or pending, 1 alarm interrupt, 2 RTC poll, 3 elapsed deadline, 4 button |
| `last_sleep_requested_seconds`, `last_sleep_actual_seconds` | Requested duration and elapsed time from snooze to wake request |
| `alarm_fallback_total`, `rtc_io_errors_total` | Fallback wakes and RTC errors since firmware startup |
| `watchdog_resets_total`, `brownout_resets_total` | Reset counts retained while SRAM survives, cleared on power-on |
| `reset_cause` | AVR reset flags, with the watchdog bit for a Timer1 restart |
| `config_crc_valid` | Valid saved settings loaded or committed |

## RAM history

Firmware 1.2.0 keeps both histories in controller RAM. They survive Pi power
cycles while the controller remains powered and clear on controller reset or
power loss. Only configuration uses EEPROM. Enable [startup collection](solar.md#power-cycles) with `--power-history`.

Send either JSON command over serial at 9600 baud. Index 0 (the default)
selects the newest record. Read through `count - 1` for older entries.
Missing records return an error.

- `{"command":"gethistory","index":0}` returns one of the last 16 events.
  `kind` is `boot`, `on` or `off`. `seq` starts at 1 on controller boot.
  `unixtime` is zero if the RTC is unavailable. `seconds` measures time in
  the previous power state independently of the RTC.
- `{"command":"getvoltage","index":0}` returns one of the last 24 hourly
  summaries for the most recent off period. `seq` identifies its boot or
  off event. `offsetSeconds` is the start relative to that event and
  `seconds` is the interval length. Five-second samples supply `minMv`,
  `meanMv` and `maxMv` in millivolts. Ignore these values when `samples`
  is zero. Power-on closes a sampled partial hour. The next power-off
  starts a new history.
