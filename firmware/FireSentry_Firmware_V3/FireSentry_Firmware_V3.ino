/*
 * FIRESENTRY - Firmware V3
 * Arduino Uno + L298N + HC-SR04 (front) + Grove ultrasonic (rear) + MQ-2
 *
 * The Arduino is the last line of safety. It does not depend on the Pi:
 *   - Motors stop if no movement command arrives for MOTOR_TIMEOUT ms.
 *   - Forward/backward are refused when the matching sensor sees an obstacle
 *     closer than SAFETY_CM, or when that sensor is faulty.
 *   - Any movement is refused while the gas interlock, pause or hazard latch is on.
 *   - It never moves on its own: power-on state is stopped.
 *   - Hardware watchdog (500 ms): if the board ever hangs (e.g. electrical noise or a supply
 *     dip from the motors), it resets itself and comes back stopped.
 *   - Soft start: motor power ramps up over RAMP_MS, with a short coast before a change of
 *     direction, to avoid the current spike of slamming from forward into reverse.
 *
 * Serial: 115200 baud, single-character commands, newline-terminated telemetry.
 *
 * Commands
 *   F/B/L/R  move (must be repeated at least every MOTOR_TIMEOUT ms to keep moving)
 *   S        stop
 *   P        pause (operator emergency stop)       -> cleared by U
 *   C        hazard latch (confirmed hazard)       -> cleared by U
 *   U        clear pause + hazard latch (motors stay stopped)
 *   V        print firmware version
 *
 * Telemetry (every TELEMETRY_INTERVAL ms)
 *   F_DIST:<cm>,B_DIST:<cm>,GAS:<adc>,LOCK:<0|1>,PAUSE:<0|1>,HAZ:<0|1>,MOVE:<F|B|L|R|S>
 *   Distance codes:  -1 = sensor fault (no echo pulse at all)
 *                   999 = nothing within range (open space)
 *
 * Replies
 *   ACK:<cmd>   BLOCKED:<reason>   FIRESENTRY_FW_V3 (V)
 *   Boot banner: FIRESENTRY_FW_V3 RESET:<POWER|EXTERNAL|BROWNOUT|WATCHDOG|...>
 */
#include <avr/wdt.h>

// Reset cause, captured before anything else runs (Optiboot leaves it in MCUSR or r2).
uint8_t resetFlags __attribute__((section(".noinit")));
void captureResetFlags(void) __attribute__((naked, used, section(".init0")));
void captureResetFlags(void) {
  __asm__ __volatile__("sts %0, r2\n" : "=m"(resetFlags) :);
}

// ---------------- Pins (unchanged from Diagnostics V2) ----------------
const int ENA = 3;
const int IN1 = 4;
const int IN2 = 5;
const int IN3 = 6;
const int IN4 = 7;
const int ENB = 9;
const int TRIG_FRONT = 11;
const int ECHO_FRONT = 12;
const int SIG_REAR = A0;
const int GAS_PIN = A2;

// ---------------- Motor configuration (tested) ----------------
const bool INVERT_LEFT = false;
const bool INVERT_RIGHT = true;
const bool SWAP_SIDES = false;
const int MOTOR_SPEED = 180;
const int TURN_SPEED = 170;

// ---------------- Safety configuration ----------------
const int SAFETY_CM = 10;                 // refuse / stop forward-backward below this (match config arduino.safety_cm)
const int GAS_LOCK_ON = 600;              // prototype ADC thresholds, not calibrated ppm
const int GAS_LOCK_OFF = 450;
const unsigned long MOTOR_TIMEOUT = 350;  // ms without a movement command -> stop
const unsigned long RAMP_MS = 120;        // soft start: PWM ramps from RAMP_START to full
const int RAMP_START = 90;
const unsigned long COAST_MS = 40;        // pause before a change of direction
const unsigned long TELEMETRY_INTERVAL = 100;
const unsigned long SENSOR_TICK = 50;     // front and rear alternate -> 10 Hz each

// Ultrasonic timing
const unsigned long ECHO_START_TIMEOUT_US = 6000;   // no rising edge in 6 ms -> fault
const unsigned long ECHO_MAX_US = 20000;            // ~343 cm; longer -> open space
const long DIST_FAULT = -1;
const long DIST_FAR = 999;

// ---------------- State ----------------
char currentCmd = 'S';
unsigned long lastMoveCmd = 0;
unsigned long lastTelemetry = 0;
unsigned long lastSensorTick = 0;
bool readFrontNext = true;

long frontRaw[3] = {DIST_FAULT, DIST_FAULT, DIST_FAULT};
long rearRaw[3] = {DIST_FAULT, DIST_FAULT, DIST_FAULT};
byte frontIdx = 0;
byte rearIdx = 0;
long frontDistance = DIST_FAULT;   // median of last 3
long rearDistance = DIST_FAULT;
long frontLatest = DIST_FAULT;     // newest raw reading
long rearLatest = DIST_FAULT;
int gasValue = 0;

bool paused = false;
bool hazardLatched = false;
bool gasLocked = false;
int targetLeft = 0, targetRight = 0;      // signed target speeds while ramping
unsigned long rampStart = 0;
bool ramping = false;

// ---------------- Motors ----------------
void setMotor(int en, int pin1, int pin2, int speed, bool invert) {
  if (invert) speed = -speed;
  if (speed > 0) {
    digitalWrite(pin1, HIGH); digitalWrite(pin2, LOW);
  } else if (speed < 0) {
    digitalWrite(pin1, LOW); digitalWrite(pin2, HIGH);
  } else {
    digitalWrite(pin1, LOW); digitalWrite(pin2, LOW);
  }
  analogWrite(en, constrain(abs(speed), 0, 255));
}

void drive(int left, int right) {
  if (SWAP_SIDES) { int t = left; left = right; right = t; }
  setMotor(ENA, IN1, IN2, left, INVERT_LEFT);
  setMotor(ENB, IN3, IN4, right, INVERT_RIGHT);
}

int rampScale(int target, unsigned long elapsed) {
  if (target == 0) return 0;
  long mag = abs(target);
  if (elapsed < RAMP_MS) mag = RAMP_START + (mag - RAMP_START) * (long)elapsed / (long)RAMP_MS;
  return target > 0 ? (int)mag : -(int)mag;
}

void startRamp(int left, int right) {
  targetLeft = left; targetRight = right;
  rampStart = millis(); ramping = true;
  drive(rampScale(left, 0), rampScale(right, 0));
}

void updateRamp() {
  if (!ramping || currentCmd == 'S') return;
  unsigned long e = millis() - rampStart;
  drive(rampScale(targetLeft, e), rampScale(targetRight, e));
  if (e >= RAMP_MS) ramping = false;
}

void stopMotors() {
  analogWrite(ENA, 0);
  analogWrite(ENB, 0);
  digitalWrite(IN1, LOW); digitalWrite(IN2, LOW);
  digitalWrite(IN3, LOW); digitalWrite(IN4, LOW);
  currentCmd = 'S';
  ramping = false;
}

void applyMotion(char cmd) {
  switch (cmd) {
    case 'F': startRamp(MOTOR_SPEED, MOTOR_SPEED); break;
    case 'B': startRamp(-MOTOR_SPEED, -MOTOR_SPEED); break;
    case 'L': startRamp(-TURN_SPEED, TURN_SPEED); break;
    case 'R': startRamp(TURN_SPEED, -TURN_SPEED); break;
    default: stopMotors(); return;
  }
  currentCmd = cmd;
}

// ---------------- Ultrasonic ----------------
// Measures echo pulse width with explicit fault/open-space handling.
// Returns DIST_FAULT if the echo line never rises (wiring/sensor fault),
// DIST_FAR if the pulse is longer than ECHO_MAX_US (nothing in range).
long measureEcho(int echoPin) {
  unsigned long t0 = micros();
  while (digitalRead(echoPin) == LOW) {
    if (micros() - t0 > ECHO_START_TIMEOUT_US) return DIST_FAULT;
  }
  unsigned long start = micros();
  while (digitalRead(echoPin) == HIGH) {
    if (micros() - start > ECHO_MAX_US) return DIST_FAR;
  }
  unsigned long width = micros() - start;
  long cm = (long)(width * 0.0343 / 2.0);
  if (cm < 2) cm = 2;
  return cm;
}

long readFront() {
  digitalWrite(TRIG_FRONT, LOW); delayMicroseconds(2);
  digitalWrite(TRIG_FRONT, HIGH); delayMicroseconds(10);
  digitalWrite(TRIG_FRONT, LOW);
  return measureEcho(ECHO_FRONT);
}

long readRear() {
  // Grove single-signal-pin ranger: same pin triggers then echoes.
  pinMode(SIG_REAR, OUTPUT);
  digitalWrite(SIG_REAR, LOW); delayMicroseconds(2);
  digitalWrite(SIG_REAR, HIGH); delayMicroseconds(10);
  digitalWrite(SIG_REAR, LOW);
  pinMode(SIG_REAR, INPUT);
  return measureEcho(SIG_REAR);
}

long median3(long a, long b, long c) {
  if (a > b) { long t = a; a = b; b = t; }
  if (b > c) { long t = b; b = c; c = t; }
  if (a > b) { long t = a; a = b; b = t; }
  return b;
}

bool tooClose(long d) {           // a valid reading that is inside the safety zone
  return d != DIST_FAULT && d != DIST_FAR && d < SAFETY_CM;
}

bool clearForMove(long filtered, long latest) {
  if (filtered == DIST_FAULT) return false;   // sensor not trustworthy
  if (tooClose(filtered)) return false;
  if (tooClose(latest)) return false;          // stop on the first close reading
  return true;
}

// ---------------- Safety ----------------
const char* blockReason(char cmd) {
  if (paused) return "PAUSED";
  if (hazardLatched) return "HAZARD";
  if (gasLocked) return "GAS";
  if (cmd == 'F' && !clearForMove(frontDistance, frontLatest)) return "FRONT";
  if (cmd == 'B' && !clearForMove(rearDistance, rearLatest)) return "REAR";
  return 0;
}

void enforceSafety() {
  if (gasValue >= GAS_LOCK_ON) gasLocked = true;
  else if (gasValue < GAS_LOCK_OFF) gasLocked = false;

  if (currentCmd != 'S') {
    if (blockReason(currentCmd) != 0 || millis() - lastMoveCmd >= MOTOR_TIMEOUT) {
      stopMotors();
    }
  }
}

// ---------------- Commands ----------------
void handleCommand(char cmd) {
  switch (cmd) {
    case 'S': stopMotors(); Serial.println(F("ACK:S")); return;
    case 'P': paused = true; stopMotors(); Serial.println(F("ACK:P")); return;
    case 'C': hazardLatched = true; stopMotors(); Serial.println(F("ACK:C")); return;
    case 'U': paused = false; hazardLatched = false; stopMotors(); Serial.println(F("ACK:U")); return;
    case 'V': Serial.println(F("FIRESENTRY_FW_V3")); return;
    case 'F': case 'B': case 'L': case 'R': break;
    default: return;   // ignore newlines and noise
  }

  const char* reason = blockReason(cmd);
  if (reason != 0) {
    stopMotors();
    Serial.print(F("BLOCKED:")); Serial.println(reason);
    return;
  }

  lastMoveCmd = millis();
  if (cmd != currentCmd) {          // same command repeated = keep-alive, no stutter
    bool wasMoving = currentCmd != 'S';
    stopMotors();
    if (wasMoving) { delay(COAST_MS); wdt_reset(); }   // let the motors coast before reversing
    applyMotion(cmd);
    Serial.print(F("ACK:")); Serial.println(cmd);
  }
}

void sendTelemetry() {
  Serial.print(F("F_DIST:")); Serial.print(frontDistance);
  Serial.print(F(",B_DIST:")); Serial.print(rearDistance);
  Serial.print(F(",GAS:")); Serial.print(gasValue);
  Serial.print(F(",LOCK:")); Serial.print(gasLocked ? 1 : 0);
  Serial.print(F(",PAUSE:")); Serial.print(paused ? 1 : 0);
  Serial.print(F(",HAZ:")); Serial.print(hazardLatched ? 1 : 0);
  Serial.print(F(",MOVE:")); Serial.println(currentCmd);
}

void readSensors() {
  if (readFrontNext) {
    frontLatest = readFront();
    frontRaw[frontIdx] = frontLatest;
    frontIdx = (frontIdx + 1) % 3;
    frontDistance = median3(frontRaw[0], frontRaw[1], frontRaw[2]);
  } else {
    rearLatest = readRear();
    rearRaw[rearIdx] = rearLatest;
    rearIdx = (rearIdx + 1) % 3;
    rearDistance = median3(rearRaw[0], rearRaw[1], rearRaw[2]);
  }
  readFrontNext = !readFrontNext;

  long sum = 0;
  for (byte i = 0; i < 4; i++) sum += analogRead(GAS_PIN);
  gasValue = sum / 4;
}

// ---------------- Main ----------------
const char* resetCause() {
  uint8_t f = resetFlags ? resetFlags : MCUSR;
  MCUSR = 0;
  if (f & _BV(WDRF)) return "WATCHDOG";
  if (f & _BV(BORF)) return "BROWNOUT";
  if (f & _BV(EXTRF)) return "EXTERNAL";
  if (f & _BV(PORF)) return "POWER";
  return "UNKNOWN";
}

void setup() {
  wdt_disable();
  const char* cause = resetCause();
  pinMode(ENA, OUTPUT); pinMode(ENB, OUTPUT);
  pinMode(IN1, OUTPUT); pinMode(IN2, OUTPUT);
  pinMode(IN3, OUTPUT); pinMode(IN4, OUTPUT);
  stopMotors();
  pinMode(TRIG_FRONT, OUTPUT); pinMode(ECHO_FRONT, INPUT);
  pinMode(SIG_REAR, INPUT); pinMode(GAS_PIN, INPUT);
  Serial.begin(115200);
  for (byte i = 0; i < 6; i++) { readSensors(); delay(SENSOR_TICK); }
  enforceSafety();
  Serial.print(F("FIRESENTRY_FW_V3 RESET:")); Serial.println(cause);
  wdt_enable(WDTO_500MS);
}

void loop() {
  wdt_reset();
  while (Serial.available() > 0) {
    handleCommand((char)Serial.read());
  }
  enforceSafety();
  updateRamp();

  unsigned long now = millis();
  if (now - lastSensorTick >= SENSOR_TICK) {
    lastSensorTick = now;
    readSensors();
    enforceSafety();
  }
  if (now - lastTelemetry >= TELEMETRY_INTERVAL) {
    lastTelemetry = now;
    sendTelemetry();
  }
}
