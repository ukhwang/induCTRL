// INA226 전력 측정 → USB 시리얼 (MIC 가 읽음)
// 한 줄 예:  POWER 4.200 W | V 12.010 | I 0.3500 A | SHUNT 0.700 mV
// 보드: Arduino UNO, 속도 9600. 업로드 후 아두이노 IDE 시리얼 모니터는 닫고 MIC 에 USB 연결.
//
// 배선 (꼭 확인)
//   INA226 VCC→5V, GND→GND, SDA→A4, SCL→A5
//   모터 + 선을 끊어서:  전원(+) → IN+ ,  IN- → 모터(+)   (전류가 션트를 지나가게)
//   VBUS 핀(있으면)은 IN- 쪽(모터 +)에 연결. 전원 GND 와 아두이노 GND 는 서로 연결.
#include <Wire.h>

const byte ADDR = 0x40;
// 모듈 위 저항에 적힌 값: R100 = 0.1 옴, R010 = 0.01 옴, R002 = 0.002 옴
const float SHUNT_OHM = 0.1;

bool readReg(byte reg, uint16_t &value) {
  Wire.beginTransmission(ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(ADDR, (byte)2) != 2) return false;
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
  }
}

void loop() {
  uint16_t rawShunt, rawBus;
  if (!readReg(0x01, rawShunt) || !readReg(0x02, rawBus)) {
    Serial.println("INA226 ERROR");
    delay(1000);
    return;
  }
  float shunt_mV = (int16_t)rawShunt * 0.0025;   // 2.5 uV / LSB
  float bus_V = rawBus * 0.00125;                 // 1.25 mV / LSB
  float current_A = (shunt_mV / 1000.0) / SHUNT_OHM;
  if (current_A < 0) current_A = -current_A;
  float power_W = bus_V * current_A;

  Serial.print("POWER ");   Serial.print(power_W, 3);
  Serial.print(" W | V ");  Serial.print(bus_V, 3);
  Serial.print(" | I ");    Serial.print(current_A, 4);
  Serial.print(" A | SHUNT "); Serial.print(shunt_mV, 3);
  Serial.println(" mV");
  delay(500);
}
