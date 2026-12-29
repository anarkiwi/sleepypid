#include <ArduinoJson.h>
#include <CRC32.h>
#include <EEPROM.h>
#include <PCF8523.h>
#include <SleepyPi2.h>
#include <Wire.h>
#include <util/atomic.h>

typedef struct configType {
  float shutdownVoltage;
  float startupVoltage;
  float shutdownRpiCurrent;
  unsigned int snoozeTimeout;
  bool overrideEnabled;
} configType;

typedef struct eepromConfigType {
  uint32_t crc;
  configType config;
} eepromConfigType;

const configType defaultConfig{
    12.8, // shutdownVoltage: 12V-30V
    13.0, // startupVoltage: 12V-30V, greater than shutdownVoltage
    150,  // shutdownRpiCurrent: 50mA-800mA
    90,   // snoozeTimeout: 90s-600s
    true, // overrideEnabled
};

const byte bufferSize = 192;
const byte alarmPin = 0;
const byte buttonPin = 1;
const byte statusLED = 13;
const byte sampleCount = 12;
const unsigned long sampleInterval = 5;
const unsigned long overrideInterval = 120;
const uint32_t minSnoozeDurationMin = 2;
const uint32_t maxSnoozeDurationMin = (24 * 60) - minSnoozeDurationMin;
typedef struct sampleType {
  float supplyVoltage;
  float rpiCurrent;
} sampleType;

typedef struct sampleStatsType {
  float supplyVoltage;
  float rpiCurrent;
  float mean1mSupplyVoltage;
  float mean1mRpiCurrent;
  float min1mSupplyVoltage;
  float min1mRpiCurrent;
  float max1mSupplyVoltage;
  float max1mRpiCurrent;
  bool meanValid;
} sampleStatsType;

bool powerState = false;
bool powerStateOverride = false;
byte i = 0;
char cmdBuffer[bufferSize] = {};
byte currentSample = 0;
sampleType samples[sampleCount] = {};
sampleStatsType sampleStats;
eepromConfigType eepromConfig;
unsigned long powerOverrideTime = 0;
unsigned long lastSetPowerTime = 0;
uint32_t snoozeUnixtime = 0;
enum class Request : byte { On, Off, Snooze };
enum Wake : byte { None, Interrupt, Clock, Deadline, Button };
Request request = Request::On;
Wake wakeReason = None;
volatile bool gotAlarm, pressed;
uint32_t alarmUnixtime, txid, requestedSeconds, actualSeconds;
uint32_t lastPollTime, snoozeTime, lastButtonTime, rtcErrors, alarmFallbacks;
bool configValid, discarding;
// Sensor reply with the command, telemetry keys and response envelope.
StaticJsonDocument<JSON_OBJECT_SIZE(15) + 208> doc;

using Error = const __FlashStringHelper *;
struct Record;
struct ResetLog {
  uint16_t magic, watchdogs, brownouts;
  byte cause;
} resets __attribute__((section(".noinit")));

// Timer1 overflow supervises the loop without a WDT reset through ATmegaBOOT.
ISR(TIMER1_OVF_vect) {
  TIMSK1 = 0;
  EIMSK = 0;
  TWCR = 0;
  UCSR0B = 0;
  resets.cause = _BV(WDRF);
  asm volatile("jmp 0" ::: "memory");
}

void supervise() {
  byte cause = MCUSR;
  MCUSR = 0;
  if ((cause & _BV(PORF)) || resets.magic != 0x5350)
    resets = {0x5350, 0, 0, 0};
  if (cause)
    resets.cause = cause;
  if (resets.cause & _BV(WDRF))
    ++resets.watchdogs;
  if (resets.cause & _BV(BORF))
    ++resets.brownouts;
  TCCR1A = 0;
  TCCR1B = _BV(CS12) | _BV(CS10);
  TCNT1 = 0;
  TIFR1 = _BV(TOV1);
  TIMSK1 = _BV(TOIE1);
}

void buttonISR() { pressed = true; }
void alarmISR() { gotAlarm = true; }

bool rtcRead(byte reg, byte *data, byte count) {
  Wire.beginTransmission(PCF8523_ADDRESS);
  Wire.write(reg);
  if (Wire.endTransmission() != 0 ||
      Wire.requestFrom(byte(PCF8523_ADDRESS), count) != count) {
    ++rtcErrors;
    return false;
  }
  while (count--)
    *data++ = Wire.read();
  return true;
}

bool rtcTime(uint32_t &epoch, bool &running, bool &batteryLow) {
  byte data[10];
  if (!rtcRead(0, data, sizeof(data)))
    return false;
  running = !(data[0] & 0x20) && !(data[3] & 0x80);
  batteryLow = data[2] & 4;
  data[3] &= 0x7f;
  for (byte j = 3; j < sizeof(data); ++j) {
    if (data[j] > 0x99 || (data[j] & 15) > 9) {
      ++rtcErrors;
      return false;
    }
    data[j] -= 6 * (data[j] >> 4);
  }
  if (data[3] > 59 || data[4] > 59 || data[5] > 23 || !data[6] ||
      data[6] > 31 || !data[8] || data[8] > 12) {
    ++rtcErrors;
    return false;
  }
  epoch = DateTime(2000 + data[9], data[8], data[6], data[5], data[4], data[3])
              .unixtime();
  return true;
}

// Sequence 1 is boot with the rails off. Actual rail changes alternate
// thereafter.
struct Transition {
  uint32_t epoch, seconds;
};
constexpr byte transitionCapacity = 16;
Transition transitions[transitionCapacity];
uint32_t transitionSeq, stateSeconds, stateTick;

struct Voltage {
  uint16_t low, high, mean, count;
};
constexpr byte voltageCapacity = 24;
constexpr uint32_t hourMs = 3600000UL;
Voltage voltages[voltageCapacity], bucket;
uint32_t bucketStart, sumMv, bucketNumber;
uint16_t lastBucketSeconds;

void finishBucket(uint16_t seconds) {
  if (bucket.count)
    bucket.mean = (sumMv + bucket.count / 2) / bucket.count;
  voltages[bucketNumber++ % voltageCapacity] = bucket;
  lastBucketSeconds = seconds;
  bucket = {};
  sumMv = 0;
}

void advanceHistory(uint32_t now) {
  uint32_t elapsed = now - stateTick;
  if (elapsed >= 1000) {
    uint32_t seconds = elapsed / 1000;
    stateSeconds += seconds;
    stateTick += seconds * 1000;
  }
  if (!powerState && now - bucketStart >= hourMs) {
    uint32_t hours = (now - bucketStart) / hourMs;
    bucketStart += hours * hourMs;
    if (hours > voltageCapacity) {
      bucketNumber += hours - voltageCapacity;
      hours = voltageCapacity;
      bucket = {};
      sumMv = 0;
    }
    while (hours--)
      finishBucket(3600);
  }
}

void sampleOffVoltage(float voltage) {
  uint16_t mv = uint16_t(voltage * 1000 + 0.5f);
  if (!bucket.count || mv < bucket.low)
    bucket.low = mv;
  if (mv > bucket.high)
    bucket.high = mv;
  sumMv += mv;
  ++bucket.count;
}

void recordTransition(uint32_t now) {
  Transition &event = transitions[transitionSeq++ % transitionCapacity];
  bool running, low;
  if (!rtcTime(event.epoch, running, low) || !running)
    event.epoch = 0;
  event.seconds = stateSeconds;
  stateSeconds = 0;
  stateTick = now;
  if (powerState) {
    if (bucket.count)
      finishBucket((now - bucketStart) / 1000);
  } else {
    bucketStart = now;
    bucketNumber = 0;
    bucket = {};
    sumMv = 0;
  }
}

void setPower(bool on) {
  if (powerState == on)
    return;
  lastSetPowerTime = millis();
  advanceHistory(lastSetPowerTime);
  powerState = on;
  SleepyPi.enablePiPower(on);
  SleepyPi.enableExtPower(on);
  recordTransition(lastSetPowerTime);
}

Error handleHistory(bool voltage) {
  byte capacity = voltage ? voltageCapacity : transitionCapacity;
  uint32_t total = voltage ? bucketNumber : transitionSeq;
  byte count = min(total, capacity);
  if (doc.containsKey(F("index")) && !doc[F("index")].is<byte>())
    return F("invalid index");
  byte index = doc[F("index")];
  if (index >= count)
    return F("no record");
  doc[F("index")] = index;
  doc[F("count")] = count;
  doc[F("capacity")] = capacity;
  uint32_t number = total - index;
  if (voltage) {
    const Voltage &v = voltages[(number - 1) % voltageCapacity];
    doc[F("seq")] = transitionSeq - powerState;
    doc[F("offsetSeconds")] = (number - 1) * 3600UL;
    doc[F("seconds")] = index ? 3600 : lastBucketSeconds;
    doc[F("samples")] = v.count;
    doc[F("minMv")] = v.low;
    doc[F("meanMv")] = v.mean;
    doc[F("maxMv")] = v.high;
  } else {
    const Transition &event = transitions[(number - 1) % transitionCapacity];
    doc[F("seq")] = number;
    doc[F("kind")] =
        number == 1 ? F("boot") : (number & 1 ? F("off") : F("on"));
    doc[F("unixtime")] = event.epoch;
    doc[F("seconds")] = event.seconds;
  }
  return nullptr;
}

void disarm() {
  detachInterrupt(alarmPin);
  gotAlarm = false;
  request = Request::On;
  alarmUnixtime = 0;
  SleepyPi.enableAlarm(false);
}

bool armAlarm(uint32_t epoch) {
  DateTime alarm(epoch);
  detachInterrupt(alarmPin);
  gotAlarm = false;
  Wire.clearWireTimeoutFlag();
  SleepyPi.setAlarm(alarm.hour(), alarm.minute());
  SleepyPi.enableAlarm(true);
  byte control, regs[4];
  if (!rtcRead(0, &control, 1) || !rtcRead(10, regs, 4))
    return false;
  if (Wire.getWireTimeoutFlag() || !(control & 2) ||
      regs[0] != alarm.minute() + 6 * (alarm.minute() / 10) ||
      regs[1] != alarm.hour() + 6 * (alarm.hour() / 10) || regs[2] != 0x80 ||
      regs[3] != 0x80) {
    ++rtcErrors;
    return false;
  }
  attachInterrupt(alarmPin, alarmISR, FALLING);
  return true;
}

// Keep the legacy CRC and configuration at EEPROM address zero.
struct Record {
  configType config;
  byte sequence;
};
byte slot, sequence;
int slotAddress(byte index) {
  return sizeof(eepromConfigType) +
         index * (sizeof(Record) + sizeof(uint32_t) + 1);
}
uint32_t checksum(const Record &record) {
  return CRC32::calculate((const uint8_t *)&record, sizeof(record));
}
void saveConfig(const configType &config) {
  Record record{config, byte(sequence + 1)};
  int address = slotAddress(slot ^ 1);
  EEPROM.update(address, 0);
  EEPROM.put(address + 1, record);
  EEPROM.put(address + 1 + sizeof(record), checksum(record));
  EEPROM.update(address, 0xa5);
  slot ^= 1;
  sequence = record.sequence;
  eepromConfig.config = config;
  configValid = true;
}

__attribute__((noinline)) void loadConfig() {
  for (byte index = 0; index < 2; ++index) {
    int address = slotAddress(index);
    if (EEPROM.read(address) != 0xa5)
      continue;
    Record record;
    uint32_t crc;
    EEPROM.get(address + 1, record);
    EEPROM.get(address + 1 + sizeof(record), crc);
    if (crc == checksum(record) &&
        (!configValid || byte(record.sequence - sequence) == 1)) {
      eepromConfig.config = record.config;
      sequence = record.sequence;
      slot = index;
      configValid = true;
    }
  }
  if (!configValid) {
    EEPROM.get(0, eepromConfig);
    configValid =
        eepromConfig.crc ==
        CRC32::calculate((uint8_t *)&eepromConfig.config, sizeof(configType));
    if (!configValid)
      eepromConfig.config = defaultConfig;
  }
}

bool getCmd() {
  if (!Serial.available())
    return false;
  char c = Serial.read();
  if (c == '\r' || c == '\n') {
    cmdBuffer[i] = 0;
    bool ready = i || discarding;
    i = 0;
    return ready;
  }
  if (i == sizeof(cmdBuffer) - 1 || !c)
    discarding = true;
  if (!discarding)
    cmdBuffer[i++] = c;
  return false;
}

Error handleGetTime() {
  uint32_t now;
  bool running, low;
  if (!rtcTime(now, running, low))
    return F("RTC read failed");
  doc[F("unixtime")] = now;
  doc[F("rtcBatteryLow")] = low;
  doc[F("rtcRunning")] = running;
  return nullptr;
}

void alarmStatus() {
  doc[F("alarmunixtime")] = alarmUnixtime;
  doc[F("alarmset")] = request == Request::Snooze;
  doc[F("txid")] = txid;
}

Error handleSetTime() {
  uint32_t now = doc[F("unixtime")];
  if (now < 946684800UL || now >= 4102444800UL)
    return F("invalid unixtime");
  SleepyPi.setTime(DateTime(now));
  if (request == Request::Snooze && alarmUnixtime > now &&
      !armAlarm(alarmUnixtime))
    return F("RTC rearm failed");
  alarmStatus();
  Error error = handleGetTime();
  if (error)
    return error;
  if (!doc[F("rtcRunning")].as<bool>() ||
      doc[F("unixtime")].as<uint32_t>() - now > 1) {
    ++rtcErrors;
    return F("RTC write failed");
  }
  return nullptr;
}

Error handleSnooze() {
  float duration = doc[F("duration")];
  if (!(duration >= minSnoozeDurationMin && duration <= maxSnoozeDurationMin) ||
      duration != uint16_t(duration))
    return F("invalid snooze duration");
  uint32_t id = doc[F("txid")];
  if (doc.containsKey(F("txid")) && (!id || !doc[F("txid")].is<uint32_t>()))
    return F("invalid txid");
  if (request == Request::Snooze)
    return F("already armed");
  uint32_t now;
  bool running, low;
  uint32_t seconds = uint32_t(duration) * 60UL;
  if (!rtcTime(now, running, low) || !running || !armAlarm(now + seconds)) {
    disarm();
    return F("RTC alarm failed");
  }
  txid = id;
  snoozeTime = millis();
  snoozeUnixtime = now;
  requestedSeconds = seconds;
  actualSeconds = 0;
  wakeReason = None;
  alarmUnixtime = now + seconds;
  request = Request::Snooze;
  DateTime alarm(alarmUnixtime), start(now);
  doc[F("alarmhour")] = alarm.hour();
  doc[F("alarmminute")] = alarm.minute();
  doc[F("hour")] = start.hour();
  doc[F("minute")] = start.minute();
  doc[F("unixtime")] = now;
  alarmStatus();
  return nullptr;
}

Error handleCancel() {
  if (!txid || doc[F("txid")].as<uint32_t>() != txid)
    return F("unknown txid");
  if (request == Request::Snooze)
    disarm();
  alarmStatus();
  return nullptr;
}

Error handleDiag() {
  doc[F("wakeReason")] = byte(wakeReason);
  doc[F("requestedSeconds")] = requestedSeconds;
  doc[F("actualSeconds")] = actualSeconds;
  doc[F("alarmFallbacks")] = alarmFallbacks;
  doc[F("rtcErrors")] = rtcErrors;
  doc[F("watchdogResets")] = resets.watchdogs;
  doc[F("brownoutResets")] = resets.brownouts;
  doc[F("resetCause")] = resets.cause;
  doc[F("configValid")] = configValid;
  return nullptr;
}

Error handleSensors() {
  sampleType *samplePtr = samples + currentSample;
  doc[F("rpiCurrent")] = samplePtr->rpiCurrent;
  doc[F("supplyVoltage")] = samplePtr->supplyVoltage;
  doc[F("mean1mSupplyVoltage")] = sampleStats.mean1mSupplyVoltage;
  doc[F("mean1mRpiCurrent")] = sampleStats.mean1mRpiCurrent;
  doc[F("min1mSupplyVoltage")] = sampleStats.min1mSupplyVoltage;
  doc[F("min1mRpiCurrent")] = sampleStats.min1mRpiCurrent;
  doc[F("max1mSupplyVoltage")] = sampleStats.max1mSupplyVoltage;
  doc[F("max1mRpiCurrent")] = sampleStats.max1mRpiCurrent;
  doc[F("meanValid")] = sampleStats.meanValid;
  doc[F("powerState")] = powerState;
  doc[F("powerStateOverride")] = powerStateOverride;
  return nullptr;
}
Error handleGetConfig() {
  doc[F("shutdownVoltage")] = eepromConfig.config.shutdownVoltage;
  doc[F("startupVoltage")] = eepromConfig.config.startupVoltage;
  doc[F("shutdownRpiCurrent")] = eepromConfig.config.shutdownRpiCurrent;
  doc[F("snoozeTimeout")] = eepromConfig.config.snoozeTimeout;
  doc[F("overrideEnabled")] = eepromConfig.config.overrideEnabled;
  return nullptr;
}

// Older daemons send cutoff and restart in consecutive single-field requests.
float pendingCutoff;
uint32_t pendingSince;
Error handleSetConfig(float cutoff) {
  configType next = eepromConfig.config;
  if (doc.containsKey(F("shutdownVoltage")))
    next.shutdownVoltage = doc[F("shutdownVoltage")];
  if (doc.containsKey(F("startupVoltage")))
    next.startupVoltage = doc[F("startupVoltage")];
  if (doc.size() == 2 && doc.containsKey(F("shutdownVoltage")) &&
      next.shutdownVoltage >= next.startupVoltage &&
      next.shutdownVoltage < 30) {
    pendingCutoff = next.shutdownVoltage;
    pendingSince = millis();
    doc[F("pendingShutdownVoltage")] = pendingCutoff;
    return handleGetConfig();
  }
  if (cutoff && doc.size() == 2 && doc.containsKey(F("startupVoltage")) &&
      millis() - pendingSince < 5000)
    next.shutdownVoltage = cutoff;
  if (doc.containsKey(F("shutdownRpiCurrent")))
    next.shutdownRpiCurrent = doc[F("shutdownRpiCurrent")];
  if (doc.containsKey(F("snoozeTimeout")))
    next.snoozeTimeout = doc[F("snoozeTimeout")];
  if (doc.containsKey(F("overrideEnabled")))
    next.overrideEnabled = doc[F("overrideEnabled")].as<bool>();
  if (!(next.shutdownVoltage >= 12 && next.startupVoltage <= 30 &&
        next.shutdownVoltage < next.startupVoltage))
    return F("invalid voltage thresholds");
  if (!(next.shutdownRpiCurrent >= 50 && next.shutdownRpiCurrent <= 800))
    return F("invalid shutdownRpiCurrent");
  if (next.snoozeTimeout < 90 || next.snoozeTimeout > 600)
    return F("invalid snoozeTimeout");
  if (!configValid || memcmp(&next, &eepromConfig.config, sizeof(next)))
    saveConfig(next);
  return handleGetConfig();
}

__attribute__((noinline)) Error dispatch(float cutoff) {
  const char *cmd = doc[F("command")];
  if (!cmd)
    return F("missing command");
  if (!strcmp_P(cmd, PSTR("sensors")))
    return handleSensors();
  if (!strcmp_P(cmd, PSTR("getconfig")))
    return handleGetConfig();
  if (!strcmp_P(cmd, PSTR("setconfig")))
    return handleSetConfig(cutoff);
  if (!strcmp_P(cmd, PSTR("defaultconfig"))) {
    saveConfig(defaultConfig);
    return handleGetConfig();
  }
  if (!strcmp_P(cmd, PSTR("gettime")))
    return handleGetTime();
  if (!strcmp_P(cmd, PSTR("settime")))
    return handleSetTime();
  if (!strcmp_P(cmd, PSTR("snooze")))
    return handleSnooze();
  if (!strcmp_P(cmd, PSTR("cancelsnooze")))
    return handleCancel();
  if (!strcmp_P(cmd, PSTR("gethistory")))
    return handleHistory(false);
  if (!strcmp_P(cmd, PSTR("getvoltage")))
    return handleHistory(true);
  if (!strcmp_P(cmd, PSTR("getdiag")))
    return handleDiag();
  if (!strcmp_P(cmd, PSTR("getlastsnooze"))) {
    doc[F("lastsnoozeunixtime")] = snoozeUnixtime;
    doc[F("lastsnoozeuptimems")] = snoozeTime;
    alarmStatus();
    return nullptr;
  }
  return F("unknown command");
}

void handleCmd() {
  digitalWrite(statusLED, HIGH);
  float cutoff = pendingCutoff;
  pendingCutoff = 0;
  Error error = nullptr;
  const char *end = strchr(cmdBuffer, '}');
  if (discarding || !end || end[1 + strspn(end + 1, " \t")] ||
      deserializeJson(doc, cmdBuffer, DeserializationOption::NestingLimit(1)) ||
      doc.size() > 6) {
    doc.clear();
    error = F("invalid command");
  } else {
    error = dispatch(cutoff);
  }
  discarding = false;
  doc[F("error")] = error ? error : F("");
  doc[F("uptimems")] = millis();
  doc[F("version")] = F("1.2.0");
  if (doc.overflowed())
    Serial.println(F("{\"error\":\"response too large\"}"));
  else {
    serializeJson(doc, Serial);
    Serial.println();
  }
  digitalWrite(statusLED, LOW);
}

void setup() {
  supervise();
  Serial.begin(9600);
  pinMode(statusLED, OUTPUT);
  loadConfig();
  Wire.setWireTimeout(25000, true);
  if (!SleepyPi.rtcInit(false))
    ++rtcErrors;
  SleepyPi.enableAlarm(false);
  recordTransition(millis());
  attachInterrupt(buttonPin, buttonISR, FALLING);
  strcpy_P(cmdBuffer, PSTR("{\"command\":\"getconfig\"}"));
  handleCmd();
  strcpy_P(cmdBuffer, PSTR("{\"command\":\"sensors\"}"));
  handleCmd();
}

#define RUNNING_MAX(x, y) x = max(x, y)
#define RUNNING_MIN(x, y) x = min(x, y)

__attribute__((noinline)) void pollSample() {
  digitalWrite(statusLED, HIGH);
  if (++currentSample == sampleCount) {
    currentSample = 0;
  }
  sampleType *samplePtr = samples + currentSample;
  samplePtr->supplyVoltage = SleepyPi.supplyVoltage();
  samplePtr->rpiCurrent = SleepyPi.rpiCurrent();
  sampleStats.supplyVoltage = samplePtr->supplyVoltage;
  sampleStats.rpiCurrent = samplePtr->rpiCurrent;

  sampleStats.mean1mSupplyVoltage = 0;
  sampleStats.mean1mRpiCurrent = 0;
  sampleStats.min1mSupplyVoltage = sampleStats.supplyVoltage;
  sampleStats.min1mRpiCurrent = sampleStats.rpiCurrent;
  sampleStats.max1mSupplyVoltage = sampleStats.supplyVoltage;
  sampleStats.max1mRpiCurrent = sampleStats.rpiCurrent;
  sampleStats.meanValid = false;

  byte validSamples = 0;
  for (byte j = 0; j < sampleCount; ++j) {
    samplePtr = samples + j;
    if (samplePtr->supplyVoltage == 0 && samplePtr->rpiCurrent == 0) {
      continue;
    }
    ++validSamples;
    sampleStats.mean1mSupplyVoltage += samplePtr->supplyVoltage;
    sampleStats.mean1mRpiCurrent += samplePtr->rpiCurrent;
    RUNNING_MIN(sampleStats.min1mSupplyVoltage, samplePtr->supplyVoltage);
    RUNNING_MIN(sampleStats.min1mRpiCurrent, samplePtr->rpiCurrent);
    RUNNING_MAX(sampleStats.max1mSupplyVoltage, samplePtr->supplyVoltage);
    RUNNING_MAX(sampleStats.max1mRpiCurrent, samplePtr->rpiCurrent);
  }

  if (validSamples) {
    sampleStats.mean1mSupplyVoltage /= validSamples;
    sampleStats.mean1mRpiCurrent /= validSamples;
    sampleStats.meanValid = validSamples == sampleCount;
  }
  digitalWrite(statusLED, LOW);
}

void checkWake(uint32_t now, bool poll) {
  uint32_t elapsed = now - snoozeTime;
  if (gotAlarm)
    wakeReason = Interrupt;
  else if (elapsed >= requestedSeconds * 1000UL)
    wakeReason = Deadline;
  else if (poll) {
    uint32_t epoch;
    bool running, low;
    if (rtcTime(epoch, running, low) && running && epoch >= alarmUnixtime)
      wakeReason = Clock;
  }
  if (wakeReason != None) {
    actualSeconds = elapsed / 1000UL;
    if (wakeReason != Interrupt)
      ++alarmFallbacks;
    disarm();
  }
}

void checkButton(uint32_t now) {
  bool event;
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) {
    event = pressed;
    pressed = false;
  }
  if (event && eepromConfig.config.overrideEnabled &&
      (!lastButtonTime || now - lastButtonTime >= 50)) {
    lastButtonTime = now;
    if (request == Request::Snooze) {
      actualSeconds = (now - snoozeTime) / 1000UL;
      disarm();
    }
    wakeReason = Button;
    request = powerState ? Request::Off : Request::On;
    setPower(!powerState);
    powerStateOverride = true;
    powerOverrideTime = now;
  }
  if (now - powerOverrideTime >= overrideInterval * 1000UL)
    powerStateOverride = false;
}

void controlPower(uint32_t now) {
  if (powerStateOverride || !sampleStats.meanValid)
    return;
  const configType &config = eepromConfig.config;
  float voltage = sampleStats.mean1mSupplyVoltage;
  bool halted = sampleStats.mean1mRpiCurrent < config.shutdownRpiCurrent;
  uint32_t timeout = config.snoozeTimeout * 1000UL;
  if (!powerState) {
    if (request == Request::On && voltage >= config.startupVoltage)
      setPower(true);
  } else if (voltage < config.shutdownVoltage) {
    setPower(false);
  } else if (request != Request::On) {
    if (halted || now - snoozeTime >= timeout)
      setPower(false);
  } else if (halted && now - lastSetPowerTime >= timeout) {
    setPower(false);
    delay(3000);
    setPower(true);
  }
}

void loop() {
  TCNT1 = 0;
  if (getCmd())
    handleCmd();
  uint32_t now = millis();
  advanceHistory(now);
  bool poll = now - lastPollTime >= sampleInterval * 1000UL;
  if (request == Request::Snooze)
    checkWake(now, poll);
  if (poll) {
    pollSample();
    if (!powerState)
      sampleOffVoltage(sampleStats.supplyVoltage);
    lastPollTime = now;
  }
  checkButton(now);
  controlPower(now);
}
