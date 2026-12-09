# 실물 교반기 자동 정지 — 전시 당일 순서

지금 배선 기준입니다.

- 모터 전원: **ADAM-3600 DO_0** (켜기/끄기만, 속도 조절 없음)
- 하부 탁도: ADAM **AI_0** / 전도도: ADAM **AI_2** (전압, V)
- 용액 온도: **ESP32 + DS18B20**, ESP32 는 **MIC USB** 에 꽂음
- 우노: 이번에는 쓰지 않음

흐름: 폰에서 시작 → MIC 가 DO_0 켬 → ADAM 값으로 "다 섞임" 판정 → MIC 가 DO_0 끔(자동 정지)

## 0. 한 번만: 설정 파일 채우기

`inductrl_stirctl/config.site.json` 에서 **두 곳**만 확인합니다.

1. `motor_do.coil_address` — ADAM 설정 화면에서 DO_0 의 "모드버스 주소"(예: `00017`)를 보고,
   앞의 0 을 떼고 **1 을 뺀 숫자**를 적습니다. `00017` → `16`, `00001` → `0`.
   DO_0 이 모드버스 표에 없으면 ADAM 화면에서 DO_0 을 **Coil** 로 추가하세요.
2. `temperature.port` — ESP32 포트. MIC 에서 `ls /dev/ttyUSB* /dev/ttyACM*` 로 확인
   (ESP32 를 뽑았다 꽂으면 새로 생기는 이름이 ESP32 입니다).

## 1. ADAM 값 확인 (읽기만, 안전)

```sh
cd ~/inductrl/inductrl_stirctl
python3 stirctl.py probe --config config.site.json
```

`<- 전압처럼 보임` 이 붙은 줄을 봅니다.
- `input` 줄에 붙으면 그대로, `holding` 줄에만 붙으면 `register_type` 을 `"holding"` 으로 바꿉니다.
- `big=` 쪽에 붙으면 그대로, `little=` 쪽에만 붙으면 `word_order` 를 `"little"` 로 바꿉니다.

## 2. 모터 3초 시험 (Neon 필요 없음)

```sh
cd ~/inductrl/webapp/mic
python3 agent.py --db /tmp/t.sqlite3 --config ../../inductrl_stirctl/config.site.json --motor-do --motor-test 3
```

모터가 3초 돌고 멈추면 성공. 반대로(켜져 있다가 꺼짐) 동작하면 `motor_do.on_value` 를 `false` 로.

## 3. 전시 실행

```sh
cd ~/inductrl/webapp/mic
export NEON_UPLOAD_URL='postgresql://...'   # 원래 쓰던 값
export MIC_SOURCE_ID='mic-01'
python3 agent.py --db ~/stir/data.sqlite3 \
  --config ../../inductrl_stirctl/config.site.json \
  --mode observe --motor-do --auto-control \
  --with-upload --upload-state ~/stir/upload-checkpoint.json
```

웹에서 모드 고르기:
- **RULE / AI**: 다 섞이면 자동 정지 (DO 방식이라 AI 의 감속 단계는 건너뜀)
- **FIXED**: 자동 정지 없이 계속 (비교용). 단, 10분(`control.max_run_seconds`)이 되면 멈춤

## 안전장치

- 웹의 정지 버튼은 언제든 바로 DO_0 을 끕니다.
- 완료 판정이 안 나와도 10분이 지나면 끕니다.
- ADAM 값이 15초 동안 안 들어오면(랜선 빠짐 등) 끕니다.
- 에이전트를 켤 때·끌 때(Ctrl+C) 항상 DO_0 을 먼저 끕니다.
- 자동 정지 명령은 배치당 한 번만 보냅니다(실패하면 배치 끝낼 때 한 번 더 끄기).

## 판정 기준(임시값)

실험 전이라 `decision.saltwater.conductivity_max_range` / `decision.caco3.turbidity_max_range` 를 **0.05 V** 로
뒀습니다. "10초 동안 값 흔들림이 0.05 V 보다 작으면 다 섞임" 이라는 뜻입니다.
실험해 보고 너무 빨리 멈추면 더 작게, 안 멈추면 더 크게 바꾸세요. 웹에는 "미검증 판정"으로 표시됩니다.

## (나중) 우노로 속도 조절

우노 + **모터 드라이버**로 바꾸면 `--motor-do` 대신 `--pwm-port /dev/ttyACM0` 을 쓰고,
AI 모드에서 빠르게(90%) → 천천히(50%) → 정지가 됩니다.
12V 는 모터 드라이버에만 연결하고, 우노와는 GND 만 같이 묶어야 합니다(우노 핀에 12V 가 닿으면 탑니다).
