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

## 짧은 명령 모음 (`cd ~/inductrl` 한 다음)

| 명령 | 하는 일 |
|---|---|
| `sh start.sh` | **전시 실행** → 브라우저 http://localhost:8080 |
| `sh demo.sh` | **리허설** (ADAM·모터·ESP32 없이 가짜 값으로 전체 연습) |
| `sh check.sh` | ADAM 센서 값 확인 (읽기만) |
| `sh temps.sh` | ESP32 온도 포트 찾기 |
| `sh motortest.sh` | 모터 3초 켰다 끄기 |
| `sh motoron.sh` / `sh motoroff.sh` | 모터 켜기 / 끄기 |
| `sh setdo.sh 2` | DO 코일 주소 바꾸기 (지금 2 = 00003) |

끝낼 때는 터미널에서 **Ctrl+C**. 터미널 창을 그냥 닫아도 모터를 먼저 끄고 꺼집니다.

## 1. 처음 한 번 확인

1. `sh check.sh` → `<- 전압처럼 보임` 이 `big=` 쪽에 붙으면 OK.
2. ESP32 에 `arduino/esp32_temp/esp32_temp.ino` 를 올려 두고(DS18B20 데이터선 = GPIO4, 4.7kΩ 풀업),
   `sh temps.sh` → `찾음: /dev/ttyUSB0 → TEMP 23.50` 이면 OK. 포트는 자동으로 찾습니다(설정 `temperature.port: "auto"`).
3. `sh motortest.sh` → 모터가 3초 돌고 멈추면 OK.

## 2. 전시 실행

`sh start.sh` → MIC 브라우저에서 **http://localhost:8080**

- **홈 위쪽(전시장 교반기)**: 재료·모드 고르고 "교반 시작". 메모(예: 1회차)를 적으면 결과 표에 같이 남습니다.
  - **FIXED** = 정해진 시간(`fixed_seconds`, 기본 120초) 돌리고 멈춤 → 비교 기준
  - **RULE** = 값이 안정되면(다 섞이면) 자동으로 멈춤
  - **AI** = RULE 과 같음(DO 방식은 속도 조절이 없어 감속 단계 없음)
- **위 메뉴 "실험 결과"** (http://localhost:8080/results)
  - 모든 실험: 켜진 시간, 다 섞임 판정 시각, 추정 에너지, 멈춘 이유, **CSV 다운로드**
  - **FIXED vs RULE 비교 카드**: 재료마다 가장 최근 FIXED 1번·RULE 1번 → 시간·에너지 몇 % 절약
  - **기준값 바꾸기**: 흔들림 기준(V), 보는 시간, 최소 교반 시간, FIXED 시간, 모터 정격 W → "저장" 하면 **다음 교반부터** 적용
- **센서 테스트**: 탁도·전도도·온도·모터 켜짐/꺼짐 실시간

에너지: 전력 센서가 없어서 **모터 정격 전력(W) × 켜진 시간** 으로 계산합니다. 모터 라벨의 W 값을
"모터 정격 전력" 칸에 넣으세요(지금은 임시 24 W). 비교는 % 라서 W 값이 조금 틀려도 절약률은 같습니다.

실험 순서 예: 소금물 FIXED 1번 → 소금물 RULE 1번 → 탄산칼슘 FIXED → 탄산칼슘 RULE → "실험 결과" 화면 캡처.

## 3. 리허설 (하드웨어 없이)

`sh demo.sh` → http://localhost:8080. 가짜 ADAM 이 켜져서, 시작을 누르면 값이 출렁이다 점점 안정됩니다.
RULE 은 1분쯤에 멈추고 FIXED 는 120초에 멈춥니다. 기록은 `~/stir/demo.sqlite3` 에 따로 남아 진짜 기록과 섞이지 않습니다.
리허설에서 바꾼 기준값은 `~/stir/demo-config.json` 에만 저장됩니다.

## 안전장치

- 비상 정지 버튼은 언제든 바로 DO_0 을 끕니다.
- 완료 판정이 안 나와도 10분(`control.max_run_seconds`)이 지나면 끕니다.
- ADAM 값이 15초 동안 안 들어오면(랜선 빠짐 등) 끕니다.
- 프로그램을 켤 때·끌 때(Ctrl+C, 창 닫기 포함) 항상 DO_0 을 먼저 끕니다.
- 자동 정지 명령은 배치당 한 번(실패하면 배치를 끝낼 때 한 번 더 끄기).
- ADAM 이 잠깐 연결을 끊어도 다시 연결해서 한 번 더 보냅니다.

## 판정 기준(임시값)

실험 전이라 흔들림 기준을 **0.05 V** 로 뒀습니다. "10초 동안 값 흔들림이 0.05 V 보다 작으면 다 섞임".
너무 빨리 멈추면 더 작게, 안 멈추면 더 크게 — "실험 결과" 화면 아래에서 바로 바꿀 수 있습니다.
웹에는 "미검증 판정"으로 표시됩니다.

## 인터넷이 생기면 (선택)

같은 명령에 `--with-upload` 를 붙이고 `export NEON_UPLOAD_URL='postgresql://...'` 를 먼저 하면
기록이 Neon 으로도 올라가 Vercel 웹에서도 보입니다(psycopg2 필요).

## (나중) 우노로 속도 조절

우노 + **모터 드라이버**로 바꾸면 `--motor-do` 대신 `--pwm-port /dev/ttyACM0` 을 쓰고,
AI 모드에서 빠르게(90%) → 천천히(50%) → 정지가 됩니다.
12V 는 모터 드라이버에만 연결하고, 우노와는 GND 만 같이 묶어야 합니다(우노 핀에 12V 가 닿으면 탑니다).
