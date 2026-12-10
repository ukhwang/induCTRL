# induCTRL
for Mic

> **MIC에서 바로 실행하려면 [RUN_MIC.md](RUN_MIC.md) 를 보세요.** (복사·붙여넣기용 명령 모음, `sh start.sh` → http://localhost:8080)

MIC 안에서 교반 센서를 읽고 혼합 완료를 판단하는 프로젝트입니다. 주 조절·확인 경로는 MIC 안의 로컬 웹앱(`http://localhost:3000`, `webapp/server.mjs`)이고, 전시장에서는 폰(Vercel → Neon DB → MIC 에이전트)으로 같은 교반기를 켜고 끌 수 있습니다.

- [MIC 수집 및 완료 판정](inductrl_stirctl/README_ko.md)에서 원본 `stirctl` 구성, 모의 실험, SQLite 기록 형식을 확인할 수 있습니다.
- [실물 교반기 — 인터넷 없이 MIC 한 대로 전시하기](EXHIBIT_HARDWARE_ko.md): ADAM DO_0 켜기/끄기, 완료 판정 자동 정지, ESP32 온도, MIC 로컬 웹 화면(localhost:8080).
- [아두이노 PWM 속도 제어](arduino/README.md)에서 우노 R3 배선, 시리얼 프로토콜, 감속·정지와 MIC 쪽 사용법을 확인할 수 있습니다.
- [교반 모니터 웹앱](webapp/README.md)에서 실시간 실험 시뮬레이터, 조회·비교·녹화 재생, Neon 업로더와 웹 수동 기록, 전시장 폰에서 실제 교반기를 켜고 끄는 양방향 제어를 설정할 수 있습니다.
- [센서 테스트와 배치 기록](webapp/README.md#센서-테스트와-배치-기록)에서 센서 다섯 칸의 연결 위치, 4단계 수신 상태(정상·지연·끊김·대기), 실험 중과 종료 후의 데이터 확인 방법을 볼 수 있습니다. 화면에는 다섯 칸이 있지만, 현재 판정에 쓰는 센서는 **상단 탁도 1개**입니다. 전도도는 보조 신호, 하단 탁도는 설치 자리가 없어 미사용, 회전 카운터와 전력 측정은 없습니다.

## 재료와 실행 입구

- 현재 쓰는 재료는 `caco3_top`(상단 탁도만)입니다. `caco3`(상단+하단)와 `caco3_bottom`(하단만)은 옛날 실험용으로 코드에 남아 있습니다.
- 실험 실행은 `stirctl.py`입니다(`observe`/`live`/`mock`). `main.py`는 읽기 전용 로거(기록만 하고 모터를 건드리지 않음)입니다.

## 실시간 실험 시뮬레이터

물(L)과 용질(g)을 넣고 `실험 시작`을 누르면 교반조 애니메이션과 함께 판정·축동력·에너지가 실시간으로 쌓이고, 끝나면 결과 카드(판정 시각·총 에너지·잔여 불균일 CV·FIXED 대비 절감)가 나옵니다. 제어 모드는 FIXED(기준 운전) / RULE(판정 엔진 정지) / AI(진단·감속 순환) 세 가지입니다.

```sh
npm --prefix webapp ci
node webapp/server.mjs        # Python(stirctl.py) + SQLite 로 실행 · http://localhost:3000
```

Python 실행이 없는 정적 호스팅에서는 같은 화면이 브라우저 엔진(`webapp/public/engine.js`, `sim.py`·`decision.py` 와 같은 물리식·판정 규칙)으로 자동 전환됩니다. Vercel Hobby(0원) 배포와 Neon 연결은 [웹앱 문서](webapp/README.md#3-vercel-배포-상세)를 따르면 됩니다.

전시장에서는 방문객이 자기 폰으로 사이트에 접속해 `교반 시작`을 누르면 Vercel → Neon DB → 현장 MIC(에이전트) → 아두이노 PWM 순서로 실제 교반이 시작되고, 센서 값이 같은 화면에 올라옵니다. 준비 절차와 당일 체크리스트는 [웹앱 문서의 전시 준비](webapp/README.md#1-전시-준비-한-번만-하면-됨)에 있습니다.
