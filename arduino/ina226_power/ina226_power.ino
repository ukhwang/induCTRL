// INA226 전력 측정 (팀 원래 코드 + 션트 값만 채움). 속도 9600.
// 한 줄 예:  Voltage: 12.010 V | Current: 0.350 A | Power: 4.204 W
// MIC 는 이 줄에서 Power 값을 읽습니다. 업로드 후 시리얼 모니터는 닫고 USB 를 MIC 에 꽂으세요.
#include <Wire.h>

const byte ADDR = 0x40;

// ★ 모듈 위 작은 저항 글자를 보고 고르세요: R100 = 0.1, R010 = 0.01, R002 = 0.002
//   0 이면 전류·전력을 안 보내고 "SHUNT CHECK" 만 나옵니다(웹에 전력 안 뜸).
const float SHUNT = 0.1;

bool readReg(byte reg, uint16_t &value) {
  Wire.beginTransmission(ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0)
    return false;
  if (Wire.requestFrom(ADDR, (byte)2) != 2)
    return false;
  value = (uint16_t)Wire.read() << 8;
  value |= Wire.read();
  return true;
}

void setup() {
  Serial.begin(9600);
  Wire.begin();
  uint16_t id;
  if (!readReg(0xFF, id) || (id & 0xFFF0) != 0x2260) {
    Serial.println("INA226 ERROR");
    while (1) delay(1000);
  }
  Serial.println("INA226 CONNECTED");
}

void loop() {
  uint16_t busRaw, shuntRaw;
  if (!readReg(0x02, busRaw) || !readReg(0x01, shuntRaw)) {
    Serial.println("READ ERROR");
    delay(500);
    return;
  }
  float voltage = busRaw * 0.00125;
  float shuntV = (int16_t)shuntRaw * 0.0000025;

  Serial.print("Voltage: ");
  Serial.print(voltage, 3);
  Serial.print(" V");

  if (SHUNT > 0) {
    float current = shuntV / SHUNT;
    if (current < 0) current = -current;   // 선을 반대로 꽂아도 양수로
    float power = voltage * current;
    Serial.print(" | Current: ");
    Serial.print(current, 3);
    Serial.print(" A");
    Serial.print(" | Power: ");
    Serial.print(power, 3);
    Serial.print(" W");
  } else {
    Serial.print(" | SHUNT CHECK");
  }
  Serial.println();
  delay(500);
}
