# 실물 교반기 — 인터넷 없이 MIC 한 대로 전시하기

지금 배선 기준입니다.

- 모터 전원: **ADAM-3600 DO_0** (켜기/끄기만)
- 하부 탁도: ADAM **AI_0** / 전도도: ADAM **AI_2** (전압, V)
- 용액 온도: **ESP32 + DS18B20**, ESP32 는 **MIC USB** 에 꽂음
- MIC 랜선(eth0) ↔ ADAM (MIC 192.168.1.10, ADAM 192.168.1.100)
- 인터넷·Neon·Vercel: **필요 없음**

흐름: MIC 화면(또는 폰)에서 시작 → MIC 가 DO_0 켬 → ADAM 값으로 "다 섞임" 판정 → MIC 가 DO_0 끔

## 0. 코드를 USB 로 옮기기 (오늘 밤 한 번)

1. 인터넷 되는 컴퓨터에서 이 주소를 열면 ZIP 이 받아집니다.
   `https://github.com/ukhwang/induCTRL/archive/refs/heads/claude/project-thread-duoy7i.zip`
2. ZIP 을 USB 에 복사 → MIC 에 꽂기
3. MIC 터미널:
   ```sh
   cd ~
   cp /media/$USER/*/induCTRL-*.zip .      # USB 안의 ZIP 복사 (경로가 다르면 파일 관리자로 복사)
   unzip -o induCTRL-*.zip
   rm -rf inductrl && mv induCTRL-claude-project-thread-duoy7i inductrl
   python3 --version                       # 3.8 이상이면 OK
   ```

**따로 설치할 것 없음.** 파이썬 기본 기능만 씁니다(pymodbus·pyserial 이 없어도 됨. 있으면 그걸 씀).

## 1. 설정 파일 두 곳 채우기

`~/inductrl/inductrl_stirctl/config.site.json` 을 열어서 (`nano` 또는 텍스트 편집기):

1. `motor_do.coil_address` — ADAM 화면에서 DO_0 의 "모드버스 주소"(예: `00017`)를 보고,
   앞의 0 을 떼고 **1 을 뺀 숫자**. `00017` → `16`, `00001` → `0`.
   DO_0 이 모드버스 표에 없으면 ADAM 화면에서 DO_0 을 **Coil** 로 추가하세요.
2. `temperature.port` — ESP32 포트. `ls /dev/ttyUSB* /dev/ttyACM*` 로 확인
   (ESP32 를 뽑았다 꽂으면 새로 생기는 이름).

## 2. 확인 두 가지

```sh
cd ~/inductrl/inductrl_stirctl
python3 stirctl.py probe --config config.site.json
```
`<- 전압처럼 보임` 이 `big=` 쪽에 붙으면 그대로. `little=` 쪽에만 붙으면 `word_order` 를 `"little"` 로,
`holding` 줄에만 붙으면 `register_type` 을 `"holding"` 으로 바꿉니다.

```sh
cd ~/inductrl/webapp/mic
python3 agent.py --db /tmp/t.sqlite3 --config ../../inductrl_stirctl/config.site.json --motor-do --motor-test 3
```
모터가 3초 돌고 멈추면 성공. 반대로 동작하면 `motor_do.on_value` 를 `false` 로.

## 3. 전시 실행 (이것 하나만)

```sh
cd ~/inductrl
python3 webapp/mic/local_server.py --config inductrl_stirctl/config.site.json --motor-do
```

- MIC 모니터의 브라우저에서 **http://localhost:8080** 열기
- DO_0 주소를 아직 못 넣었으면 `--motor-do` 대신 `--no-motor` → 모터 없이 센서 값만 기록·표시
- 끝낼 때는 터미널에서 **Ctrl+C** (모터를 먼저 끄고 종료)
- 공유기가 있으면: MIC 와 ADAM 을 공유기 랜 포트에 같이 꽂고, 같은 와이파이의 폰에서
  터미널에 찍힌 `http://<MIC 주소>:8080` 으로 접속

화면
- **홈 위쪽(전시장 교반기)**: 실제 모터 시작·비상 정지. RULE/AI = 다 섞이면 자동 정지,
  FIXED = 자동 정지 없음(비교용, 10분이 되면 멈춤). DO 방식이라 AI 의 감속 단계는 없습니다.
- **홈 아래(시뮬레이터)·결과 비교**: FIXED/RULE/AI 에너지 비교. 브라우저 안에서 계산돼 인터넷이 필요 없습니다.
- **센서 테스트**: 하부 탁도·전도도·온도 실시간 값

## 안전장치

- 비상 정지 버튼은 언제든 바로 DO_0 을 끕니다.
- 완료 판정이 안 나와도 10분(`control.max_run_seconds`)이 지나면 끕니다.
- ADAM 값이 15초 동안 안 들어오면(랜선 빠짐 등) 끕니다.
- 프로그램을 켤 때·끌 때 항상 DO_0 을 먼저 끕니다.
- 자동 정지 명령은 배치당 한 번(실패하면 배치를 끝낼 때 한 번 더 끄기).

## 판정 기준(임시값)

실험 전이라 `decision.saltwater.conductivity_max_range` / `decision.caco3.turbidity_max_range` 를 **0.05 V** 로
뒀습니다. "10초 동안 값 흔들림이 0.05 V 보다 작으면 다 섞임" 이라는 뜻입니다.
너무 빨리 멈추면 더 작게, 안 멈추면 더 크게. 웹에는 "미검증 판정"으로 표시됩니다.

## 인터넷이 생기면 (선택)

같은 명령에 `--with-upload` 를 붙이고 `export NEON_UPLOAD_URL='postgresql://...'` 를 먼저 하면
기록이 Neon 으로도 올라가 Vercel 웹에서도 보입니다(psycopg2 필요).

## (나중) 우노로 속도 조절

우노 + **모터 드라이버**로 바꾸면 `--motor-do` 대신 `--pwm-port /dev/ttyACM0` 을 쓰고,
AI 모드에서 빠르게(90%) → 천천히(50%) → 정지가 됩니다.
12V 는 모터 드라이버에만 연결하고, 우노와는 GND 만 같이 묶어야 합니다(우노 핀에 12V 가 닿으면 탑니다).
