# sleepypid

The [latest GitHub release](https://github.com/anarkiwi/sleepypid/releases/latest)
pairs the SleepyPi firmware (`sleepypi.hex`) with the Raspberry Pi daemon
(`sleepypid.tar.gz`). The archive includes `sleepypid.py`, `requirements.txt`,
a sample systemd unit and the license. Adapt the unit's paths and battery
settings to your installation.

To publish a release, push a tag of the form `vMAJOR.MINOR.PATCH` to GitHub.
The release workflow builds both assets and publishes them with `SHA256SUMS`.

## Flash a release from macOS

Install the latest [Arduino IDE](https://www.arduino.cc/en/software) in
`/Applications` and quit the IDE to free the serial port. In Terminal, use the
bundled CLI to install Arduino AVR Boards. The prebuilt firmware needs no
sketch libraries.

```sh
cli="/Applications/Arduino IDE.app/Contents/Resources/app/lib/backend/resources/arduino-cli"
"$cli" core update-index
"$cli" core install arduino:avr
"$cli" board list
```

Keep the SleepyPi disconnected from the Raspberry Pi. Fit the
[programming adapter](https://spellfoundry.com/product/sleepy-pi-external-programming-adapter-console/),
power the SleepyPi over USB-C and connect the adapter to the Mac over Micro-USB.
Run `"$cli" board list` again and note the new `/dev/cu.*` port, even if
the board is listed as unknown.

In the same Terminal session, download the release into an empty directory.
Check that both files report `OK` before flashing.

```sh
release=https://github.com/anarkiwi/sleepypid/releases/latest/download
curl -fLO "$release/sleepypi.hex" &&
curl -fLO "$release/sleepypid.tar.gz" &&
curl -fLO "$release/SHA256SUMS" &&
shasum -a 256 -c SHA256SUMS
```

Replace the example port below with the new port. Upload and verify the
firmware using the Arduino Fio board profile. Fio matches the
[SleepyPi's 8 MHz ATmega328P](https://spellfoundry.com/product/sleepy-pi-2/)
and uploads at 57,600 baud. The [classic Uno profile](https://github.com/arduino/ArduinoCore-avr/blob/master/boards.txt)
assumes 16 MHz and 115,200 baud, which can cause upload failures and
incorrect timing if you build from source.

```sh
port=/dev/cu.usbserial-EXAMPLE
"$cli" upload --fqbn arduino:avr:fio --port "$port" --input-file sleepypi.hex --verify
```

Firmware 1.2.0 accepts the existing daemon's serial commands and reads
legacy EEPROM settings. You can flash it first and upgrade the daemon later.
Leave scheduled shutdown disabled until the new daemon and
[RTC setup](docs/rtc.md) are verified.

After a successful upload, check the LED and open the serial monitor with
`"$cli" monitor --port "$port" --config baudrate=9600`. Send `{"command":"getconfig"}`
followed by Enter. Check the version, cutoff, restart voltage and shutdown
current against your battery configuration. Press Ctrl-C to exit,
disconnect both USB cables and remove the adapter before fitting the SleepyPi
to the Raspberry Pi.

See [RAM history](docs/rtc.md#ram-history) for power events and off-time voltage readings.

## Flash from source in the Arduino IDE

Connect the adapter as above. Open [sleepypi.ino](sleepypi/sleepypi.ino),
select **Arduino AVR Boards → Arduino Fio** and the adapter's port. Use Library
Manager to install **Sleepy Pi 2**, **PCF8523**, **Time**, **LowPower_LowPowerLab**,
**ArduinoJson 6.21.5** and **CRC32**. Select **Verify**, then **Upload**. Check the
Serial Monitor at 9600 baud and disconnect as above.

## Daemon

`sleepypid/sleepypid.py` polls the SleepyPi hat over serial, manages sleep/wake
duty cycling, and logs telemetry. Leave `--sleepscript` unset for monitoring.
Sleep intervals use whole minutes, with `--minsleepmins` and `--maxsleepmins`
defaulting to 15 and 345. The daemon confirms the alarm before shutdown
and requests cancellation if the shutdown script fails.

## Solar and cycle monitoring

Enable `--power-history` with firmware 1.2.0 to read completed power cycles
and off-time voltage summaries on daemon startup. Enable `--solar-monitor`
to estimate hourly solar output and the next 24 hours of energy balance.
Supply site and hardware settings through a private `--argjson` file.
See [solar monitoring](docs/solar.md) for inputs, metrics and limitations.

The [offline planner](docs/planner.md) fits Fronius generation to battery
recoveries and replays the optional `--daylight-priority` schedule.

## Sleep policy

`--soc-sleep-gamma` shapes the state-of-charge duty curve. Optional
`--winter-duty-scale`, `--forecast-duty-scale` and
`--not-charging-duty-scale` multiply that duty. Each defaults to 1.
Seasonal scaling uses latitude. Forecast scaling uses daily irradiation
relative to clear sky. With [predictive scheduling](docs/planner.md#live-predictive-scheduling), hourly solar forecasts drive bounded sleeps and reserve daytime service. Otherwise solar budget and cycle monitoring have no direct
effect on the duty calculation.

## Prometheus metrics

By default the daemon exposes its current sensor values and derived state as
Prometheus gauges on port `9110` (override with `--prometheus-port`, disable
with `--no-prometheus`). Point a Prometheus scrape at `http://<host>:9110/metrics`
instead of parsing the log file. All metrics are prefixed `sleepypi_`, e.g.
`sleepypi_mean1mSupplyVoltage`, `sleepypi_mean1mRpiCurrent`, `sleepypi_soc`,
`sleepypi_powerState`, and `sleepypi_cputempc`.

When forecast scaling or solar monitoring is enabled, these are also exported:

- `sleepypi_forecast_factor` — expected clear-sky fraction `[0,1]` (1 = clear).
- `sleepypi_forecast_duty_scale` — multiplier applied to duty.
- `sleepypi_forecast_age_seconds` — age of the forecast in use (`-1` if none).
- `sleepypi_forecast_fetch_ok` / `sleepypi_forecast_fetch_error` — `1/0` for the
  last attempt's outcome.
- `sleepypi_forecast_source_<provider>` — `1` for the active provider, else `0`.
- `sleepypi_forecast_errors_<provider>` — cumulative fetch failures per provider,
  persisted across restarts so a failing source can be alerted on.

## RTC ownership

The hat's firmware is the sole owner of its PCF8523 RTC, which it uses to wake
the Pi. Don't bind the Linux `rtc-pcf8523` driver or write the RTC from the
host; the daemon keeps the system clock and the RTC in sync over serial. See
[docs/rtc.md](docs/rtc.md) for host setup and the `--rtc-*` options.

## Running the tests

Formatting (black), lint (pylint), tests with coverage (pytest) and pysayme all
run inside Docker:

```
docker build --target test .
docker build --target firmware --output type=local,dest=dist .
```

