# MIC 실행 방법 (복사해서 붙여넣기)

MIC-711에는 인터넷과 node가 없어도 됩니다. 파이썬만으로 돌아갑니다.
아래 회색 칸을 **한 칸씩** 복사해서 MIC 터미널에 붙여넣고 Enter 를 누르세요.
(터미널에 붙여넣기: `Ctrl + Shift + V`)

---

## 0. 코드 옮기기 (노트북 → USB → MIC)

1. 노트북에서 이 주소로 ZIP 받기:
   https://github.com/ukhwang/induCTRL/archive/refs/heads/main.zip
2. ZIP 파일을 USB에 넣고 MIC에 꽂기
3. MIC에서 ZIP 파일을 **홈 폴더**로 복사

예전 폴더를 치우고 새로 풀기:

```
cd ~ && rm -rf induCTRL-main && unzip -o main.zip
```

> ZIP 이름이 `induCTRL-main.zip` 이면 `main.zip` 대신 그 이름을 쓰세요.

폴더로 들어가기 (**아래 명령은 전부 이 폴더 안에서 칩니다**):

```
cd ~/induCTRL-main
```

---

## 1. 센서 값 확인 (읽기만, 모터 안 움직임)

```
sh check.sh
```

- **상부 탁도 = 주소 0**, **전도도 = 주소 2** 에 숫자(전압)가 나오면 OK
- 숫자가 안 나오면: ADAM 랜선, ADAM 전원, MIC 주소(192.168.1.10) 확인

온도는 **ESP32 → ADAM** 으로 들어옵니다 (EdgeLink 태그 `tempsensor:temperature`).
MIC 는 ADAM 에서 온도를 읽습니다. 처음 한 번만 아래 "온도 설정" 을 하세요.

---

## 2. 모터 확인

3초 켰다가 끄기:

```
sh motortest.sh
```

계속 켜기 / 끄기:

```
sh motoron.sh
```

```
sh motoroff.sh
```

> 릴레이 불은 켜지는데 모터가 안 돌면 **프로그램 문제가 아닙니다.**
> 12V 전원과 릴레이 출력 선을 확인하세요.

---

## 3. 전시 화면 켜기 (진짜 센서 + 진짜 모터)

```
sh start.sh
```

그다음 MIC 브라우저에서:

```
http://localhost:8080
```

- 재료 **탄산칼슘**(기본) 고르고 **시작** → 모터 켜짐
- 오른쪽 **실시간 센서** 칸에 상부 탁도 · 전도도 · 온도 · 전력이 계속 바뀌며 나옵니다
- 실험이 끝나면 그 아래 **실험 결과** 칸이 자동으로 뜹니다 (시간, 멈춘 이유, 평균/범위, CSV 받기)
- 상부 탁도가 10초 동안 거의 안 흔들리면(0.05V 이내) "다 섞임" → **모터 자동으로 꺼짐**
- 최소 30초는 돌리고, 10분이 지나면 무조건 꺼짐 (안전)
- 실험 결과·CSV 받기: `http://localhost:8080/results`

끄기: 터미널에서 `Ctrl + C`

---

## 4. 연습 모드 (ADAM·모터 없이 흐름만 보기)

```
sh demo.sh
```

브라우저: `http://localhost:8080` → 시작 누르면 가짜 값으로 1분쯤 뒤 자동 정지.
연습 기록은 진짜 기록과 섞이지 않습니다.

---

## 온도 설정 (처음 한 번)

1. EdgeLink 웹(https://192.168.1.100)에서 **Modbus 서버(슬레이브) 주소 표**를 엽니다.
   AI_0 = 30001, DO_0 = 00003 이 나와 있던 그 화면입니다.
2. 거기에 태그 `tempsensor:temperature` 를 **추가**합니다 (자료형 Float, 저장/적용).
3. 표에 나온 주소를 봅니다. 예: `40011` → 숫자 **10** (`40001` 을 빼면 됨)
   - `3xxxx` 로 나오면 `30001` 을 빼고, 아래 명령 끝에 `input` 을 붙이세요.
4. MIC 에서 (10 자리에 내 숫자):

```
sh settemp.sh 10
```

`3xxxx` 주소였으면:

```
sh settemp.sh 10 input
```

5. 확인 (20~30 근처 숫자가 나오면 OK):

```
sh checktemp.sh
```

---

## 전력 (아두이노 INA226)

0. **처음 한 번:** 노트북 아두이노 IDE 로 `arduino/ina226_power/ina226_power.ino` 를 업로드합니다 (팀 원래 코드 + 션트 값).
   - 맨 위 `SHUNT` 를 모듈 위 저항 글자에 맞추세요: `R100` = 0.1, `R010` = 0.01, `R002` = 0.002
   - 시리얼 모니터(9600)에 `Voltage: … V | Current: … A | Power: … W` 가 나오면 OK.
     (`SHUNT CHECK` 만 나오면 SHUNT 가 0 인 것 → 웹에 전력이 안 뜹니다)
1. **아두이노 IDE 의 시리얼 모니터를 닫습니다.** (열려 있으면 MIC 가 못 읽음)
2. 아두이노 USB 케이블을 **MIC** 에 꽂습니다.
3. 확인 (`… W` 숫자가 나오면 OK):

```
sh power.sh
```

4. 그다음 `sh start.sh` 를 켜면, 교반하는 동안 화면에 **모터 전력(W)** 이 나오고
   에너지(Wh)도 측정값으로 계산합니다.

안 되면 아두이노가 보내는 글자를 그대로 봅니다 (사진 찍어서 보내 주세요):

```
sh rawserial.sh
```

글자가 깨져 보이면:

```
sh rawserial.sh 9600
```

---

## 비상 정지

- 화면의 **정지** 버튼 = 센서 읽기를 먼저 끊고 모터를 바로 끕니다 (1초 안쪽).
- 화면이 멈췄으면 새 터미널에서:

```
sh motoroff.sh
```

- 그래도 돌면 **모터 전원을 직접** 끄세요.

---

## 문제 생겼을 때

| 증상 | 해결 |
|---|---|
| `No such file or directory` | `cd ~/induCTRL-main` 를 먼저 치세요 |
| `Address already in use` (8080) | 이미 켜져 있음. 다른 터미널에서 `Ctrl + C` 로 끄거나 아래 명령 |
| 화면에 BLOCKED / unmapped | 옛 `config.json` 으로 켠 것. 꼭 `sh start.sh` 로 켜세요 |
| "미검증 판정" 표시 | 정상입니다. 기준값이 아직 임시라는 뜻 |
| 맑은 물인데 "다 섞임" | 기준값이 임시라 그럴 수 있음. 실험으로 값 잰 뒤 결과 화면에서 조정 |
| `Connection ... timed out` 가 계속 | 최신 ZIP 인지 확인(기다리는 시간 1초로 고침). EdgeLink 웹 창은 닫고 실행 |
| `전력 줄이 안 들어옵니다` | 아두이노 IDE 시리얼 모니터 닫기 → USB 다시 꽂기 → `sh rawserial.sh` 사진 보내기 |
| `node: not found` | node 필요 없음. 위의 `sh` 명령만 쓰세요 |
| 모터가 안 꺼진 것 같음 | `sh motoroff.sh` |

8080 을 쓰는 프로그램 강제로 끄기:

```
pkill -f local_server.py
```

---

## 참고 (설정 값)

- 설정 파일: `inductrl_stirctl/config.site.json`
- ADAM `192.168.1.100` · 상부 탁도 AI_0(주소 0) · 전도도 AI_2(주소 2) · 모터 DO_0(코일 주소 2, 끄기 = false)
- 하부 탁도는 쓰지 않습니다.
- 온도: ADAM 태그 `tempsensor:temperature` (주소는 `sh settemp.sh` 로 넣음)
- ADAM 읽기 기다리는 시간 1초, 1초에 한 번 읽음
