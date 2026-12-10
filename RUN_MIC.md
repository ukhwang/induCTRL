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

온도(ESP32) 확인:

```
sh temps.sh
```

`TEMP 23.50` 처럼 나오면 OK.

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

- 재료 **탄산칼슘** 고르고 **시작** → 모터 켜짐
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

## 문제 생겼을 때

| 증상 | 해결 |
|---|---|
| `No such file or directory` | `cd ~/induCTRL-main` 를 먼저 치세요 |
| `Address already in use` (8080) | 이미 켜져 있음. 다른 터미널에서 `Ctrl + C` 로 끄거나 아래 명령 |
| 화면에 BLOCKED / unmapped | 옛 `config.json` 으로 켠 것. 꼭 `sh start.sh` 로 켜세요 |
| "미검증 판정" 표시 | 정상입니다. 기준값이 아직 임시라는 뜻 |
| 맑은 물인데 "다 섞임" | 기준값이 임시라 그럴 수 있음. 실험으로 값 잰 뒤 결과 화면에서 조정 |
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
