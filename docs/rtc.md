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

- **NTP synchronized** (`timedatectl show -p NTPSynchronized` is `yes`): the
  system clock is the reference. If the RTC is off by more than
  `--rtc-max-drift` seconds (default 2) it is set with `settime`.
- **Not synchronized** (typically at boot, before the network is up): the
  system clock is stepped forward to the RTC time if the RTC is running, its
  time is plausible, and it is ahead by more than `--rtc-max-drift`. The clock
  is never stepped backwards: systemd-timesyncd's saved clock only moves
  forward, so an RTC behind it is the one that is wrong. Stepping needs
  `CAP_SYS_TIME`.
- If the kernel driver is bound the daemon prints a warning to stderr.

Each sync is logged and exported to Prometheus:

| Metric | Meaning |
| --- | --- |
| `sleepypi_rtc_sync_ok` | `1` if `gettime` succeeded |
| `sleepypi_rtc_offset_seconds` | RTC time minus system time |
| `sleepypi_ntp_synced` | `1` if the system clock was NTP synchronized |
| `sleepypi_rtc_set` | `1` if the RTC was set from the system clock |
| `sleepypi_clock_stepped` | `1` if the system clock was stepped to the RTC |
| `sleepypi_rtc_kernel_driver` | `1` if the kernel `pcf8523` driver is bound |

Only `sleepypi_rtc_sync_ok` is updated when `gettime` fails.

## What the firmware does

From firmware 1.0.5, `settime` re-arms any pending alarm against the new time.
A snooze also keeps a `millis()` deadline and checks whether the RTC has passed
the alarm time, so the Pi is woken even if the alarm interrupt is lost.
