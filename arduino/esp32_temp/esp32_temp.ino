/*
 * esp32_temp — DS18B20 용액 온도를 1초마다 USB 시리얼로 보냅니다.
 *
 * MIC 에이전트(webapp/mic/agent.py --temp-port ...)가 이 줄을 읽어 웹의 '용액 온도' 칸에 올립니다.
 * 보내는 형식: "TEMP 23.50"  (섭씨, 한 줄에 하나)
 * 센서가 빠지면 "TEMP none" 을 보내고, MIC 는 그 줄을 무시합니다.
 *
 * 배선 (DS18B20 3선)
 *   빨강(VDD) → ESP32 3.3V
 *   검정(GND) → ESP32 GND
 *   노랑(DATA) → ESP32 GPIO 4  (아래 PIN_TEMP 를 바꾸면 다른 핀도 됨)
 *   노랑과 3.3V 사이에 4.7kΩ 저항 1개 (모듈형 보드면 이미 붙어 있음)
 *
 * 필요한 라이브러리 (Arduino IDE → 라이브러리 매니저): OneWire, DallasTemperature
 */
#include <OneWire.h>
#include <DallasTemperature.h>

const int PIN_TEMP = 4;
const unsigned long SERIAL_BAUD = 115200;
const unsigned long PERIOD_MS = 1000;

OneWire oneWire(PIN_TEMP);
DallasTemperature sensors(&oneWire);
unsigned long lastMs = 0;

void setup() {
  Serial.begin(SERIAL_BAUD);
  sensors.begin();
  sensors.setResolution(12);
  sensors.setWaitForConversion(false);  // 변환을 기다리며 멈추지 않음
  sensors.requestTemperatures();
  lastMs = millis();
}

void loop() {
  unsigned long now = millis();
  if (now - lastMs < PERIOD_MS) {
    return;
  }
  lastMs = now;
  float c = sensors.getTempCByIndex(0);
  if (c == DEVICE_DISCONNECTED_C || c == 85.0) {
    Serial.println("TEMP none");
  } else {
    Serial.print("TEMP ");
    Serial.println(c, 2);
  }
  sensors.requestTemperatures();  // 다음 1초 동안 변환
}
