# InduCTRL 센서 퓨전 판정 명세 (SENSOR_FUSION_SPEC)

> 대상 저장소: `ukhwang/induCTRL` · 기준 커밋 `fe3bd83` (2026-12-10)
> 작성: 2026-12-11, 지욱 님 승인 후 작성한 **구현 제안서**입니다. 이 문서만으로 코드를 고칠 수 있게 썼고, 문서 작성 시점에 코드는 아직 수정하지 않았습니다.
> 적용 담당: Claude 코딩 세션 (이 문서를 읽고 브랜치를 따서 수정 → 테스트 → 머지)

---

## 1. 한 줄 요약

지금 판정은 **상부 탁도(`turbidity_top`)의 10초 변동폭 < 0.05 V** 하나만 봅니다. 여기에 이미 수집 중인 **전력(INA226 `power_w`)** 과 **온도(`temp_c`)** 를 판정에 참여시켜, 탁도 센서가 포화(고탁도에서 값이 바닥에 붙음)해도 오판하지 않고 배치량·수온이 달라도 판정이 흔들리지 않는 **복합(퓨전) 정지 조건**을 만듭니다. 하드웨어 추가 없음, 센서·배선 변경 없음, 기존 동작은 그대로 두고 **게이트만 덧붙입니다.**

목표 동작(지욱 님 승인 내용, 2026-12-11 03:4x):

> 온도 보정 최소 시간이 지난 뒤 + **탁도 안정도(가중 0.6)** 와 **전력 부하 안정도(가중 0.4)** 가 모두 기준을 넘었을 때 정지

초기 실측 데이터가 적으므로 모든 임계값은 `config.site.json`에서 바꿀 수 있게 넣고, 12/16 리허설 로그를 보고 튜닝합니다. 12/17 전시는 이 기본값으로 돌아가야 하므로 **"센서·설정이 없으면 기존 판정으로 100% 폴백"** 을 설계 제1원칙으로 둡니다.

---

## 2. 기준 커밋에서 확인한 사실 (추측 아님)

아래는 `fe3bd83` 소스를 직접 읽고 확인한 내용입니다. 수정할 때 이 동작을 깨지 마세요.

| # | 사실 | 위치 |
|---|---|---|
| 1 | 판정 엔진은 재료별 채널만 봅니다. 현재 현장 재료는 `caco3_top` = `(turbidity_top,)` 한 채널입니다. | `inductrl_stirctl/inductrl/models.py` `MATERIAL_CHANNELS` |
| 2 | 판정 조건은 `decision.caco3_top`의 `turbidity_top_min`/`turbidity_top_max`(현재 둘 다 `null`)와 `turbidity_max_range`(**0.05 V**)입니다. 10초 창의 `max−min > 0.05`이면 `range:turbidity_top` 사유로 후보가 막힙니다. | `inductrl_stirctl/inductrl/decision.py:196 _threshold_failures`, `:207 check()` |
| 3 | 후보는 `min_stir_seconds`(30 s) + 창 채움 + 커버러지 90% + `hold_seconds`(3 s) 유지 후 배치당 1회 기록됩니다. 후보 이벤트의 `window_stats`에 채널별 `min/max/mean/n`이 담깁니다. | `inductrl_stirctl/inductrl/decision.py:74 update`, `:156 _evaluate` |
| 4 | `temp_c`는 판정 채널이 아닙니다. ADAM 경유 온도는 `runner._adam_temp()`가 **readings 테이블에만** INSERT 하고(2초 간격), 판정에는 전달되지 않습니다. | `inductrl_stirctl/inductrl/runner.py:340 _adam_temp` |
| 5 | 전력 `power_w`도 판정에 없습니다. `AutoControl._record_power()`가 readings에 1행씩 쓰고 `power_samples`, `power_sum_w`, `power_max_w`, `energy_meas_wh`를 누적할 뿐입니다. **10초 창 통계는 어디에도 없습니다.** | `webapp/mic/autoctl.py:353 _record_power` |
| 6 | 현장 전력은 `power.mode = "supply_x_current"`: `전력 = 24.0 V × (|I| − 0.038 A)`. 실측 평균은 약 7 W 수준(`run_summary.power_avg_w`). | `config.site.json` `power` |
| 7 | 현장 실행은 `start.sh` → `webapp/mic/local_server.py` 한 프로세스입니다. `local_server`가 `AutoControl(temp=…, power=…)`를 만들고 `settings_loader`로 **배치 시작마다** `config.site.json`의 `control` 블록을 다시 읽습니다. | `local_server.py:739`, `start.sh` |
| 8 | `temperature.source = "adam"`이면 `local_server`는 `TempReader`를 만들지 않아 **`AutoControl.temp = None`** 입니다. 이 경우 온도는 `runner`가 넣은 readings 행으로만 존재합니다. → 온도를 판정에 쓰려면 **DB에서 읽는 경로가 필요합니다.** (7.1.6) | `local_server.py:709-718` |
| 9 | `config.site.json`의 `temperature.address_zero_based`는 **`null`** 입니다. 이 값이 비면 `_adam_temp()`가 즉시 return 하므로 **지금 이 설정 그대로면 `temp_c` 행 자체가 쌓이지 않습니다.** ADAM 표기가 `30005`이면 `30005 − 30001 = 4`를 넣습니다(`RUN_MIC.md` 규칙). | `config.site.json`, `RUN_MIC.md:160-163` |
| 10 | "섞을 재료 없음" 판정은 배치 **전체** `MIN/MAX/AVG` 기준입니다. `spread < no_material_range(0.1 V)`이면 재료 없음, 또는 `clear_water_v`(현재 `null`) ±`clear_water_margin(0.2)` 근처면 재료 없음. **포화 대역(avg≈0.035 V)에서도 `spread`가 작으면 그대로 발동합니다.** | `autoctl.py:264 _no_material`, `BatchDb.channel_stats` `:111` |
| 11 | `results.compare()`는 재료별로 모드마다 **가장 최근 1건**을 골라 비교합니다. `water_l`/`solute_g`는 표시만 하고 **비교 조건에 쓰지 않습니다.** `solute_g == 0`(맑은 물)만 제외합니다. | `results.py:130 compare` |
| 12 | `control_settings()`는 `DEFAULT_CONTROL`에 있는 키만 채택하고, **`None` 값은 `clear_water_v` 한 키만 예외적으로 통과**시킵니다. 새 키를 추가할 때 이 필터를 고치지 않으면 설정이 조용히 무시됩니다. | `autoctl.py:71 control_settings` |
| 13 | `validate_config()`는 **모르는 키를 오류로 보지 않습니다**. 따라서 `control`/`decision`에 새 키를 넣어도 검증은 통과합니다(값 형 검사만 있는 키는 따로). | `inductrl/config.py:124 validate_config` |
| 14 | `/results` 화면은 `results.render_page()`가 그리고, 비교 JSON은 `/api/results`가 그대로 내보냅니다. 새 필드를 `compare()`에 넣으면 두 곳에 함께 나옵니다. | `results.py:424`, `local_server.py:508` |
| 15 | 기준 테스트: `webapp/mic` 60개 통과, `inductrl_stirctl` 177개 통과(2 skip). 이 숫자를 기준선으로 씁니다. | 9.4 실행 명령 |

---

## 3. 지금 구조의 맹점 3가지

**(1) 단일 탁도 + 고정 절대폭 0.05 V**
가루가 많아 용액이 진해지면 센서 출력이 바닥(관측: 약 0.035 V)에 붙어 흔들림이 사라집니다. 흔들림이 사라지면 `range` 조건은 "다 섞임"으로 통과하고, 동시에 `spread < 0.1 V`라서 `_no_material()`이 "섞을 재료 없음(맑은 물)"로 오판합니다. **실제로는 가장 진한 상태인데 멈추는** 경우입니다.

**(2) 배치량이 바뀌면 절대폭이 안 맞음**
물 1 L·200 g 배치와 2 L·400 g 배치의 자연 흔들림 크기가 다릅니다. 0.05 V는 한쪽에서 너무 엄격하고 다른 쪽에서 너무 느슨합니다.

**(3) 온도·전력이 데이터로만 존재**
수온이 낮으면 점도 상승(25 °C 0.890 mPa·s → 20 °C 1.002 → 15 °C 1.138, 약 +2.6 %/°C)으로 용해가 늦는데, 최소 교반 시간은 30 s 고정입니다. 전력은 Wh 적분에만 쓰이고 "덩어리가 돌아 부하가 출렁이는지"는 아무도 보지 않습니다.

---

## 4. 설계 원칙

1. **게이트 추가 방식(AND).** 판정 엔진(`decision.py`)은 그대로 두고, `AutoControl`이 "후보가 나왔다"를 받은 뒤 **정지 직전에 퓨전 게이트를 통과해야만** 모터를 끕니다. 후보 시각·기존 테스트를 건드리지 않아 전시 리스크가 가장 작습니다.
2. **폴백 우선.** 전력 창 표본이 부족하거나 온도가 없으면 그 게이트는 **통과(pass)** 처리하고 사유만 기록합니다. 센서 하나 빠져도 교반은 지금처럼 동작해야 합니다.
3. **설정 가능.** 임계값은 전부 `config.site.json`의 `control` 블록(및 Phase 2의 `decision` 블록)에 두고, `/results` 화면에서도 바꿀 수 있게 `results.SETTINGS_FIELDS`에 넣습니다.
4. **설명 가능.** 정지·보류 때마다 어떤 값 때문에 보류했는지 `events`에 남깁니다. 발표에서 "센서 퓨전"이라고 말하려면 로그로 보여 줄 수 있어야 합니다.
5. **전시 안전판.** 게이트가 계속 막아 `max_run_seconds`(600 s)까지 가면 전시가 망칩니다. 후보가 뜬 뒤 `fusion_max_hold_seconds`(기본 120 s)가 지나면 게이트를 우회하고 정지하되, 우회 사실을 이벤트로 남깁니다(포화+전력없음 조합만 예외, 7.1.8).

---

## 5. 지표 정의

기호: `P(t)` = 모터 전력(W, 켜진 동안), `T(t)` = 상부 탁도(V), `cand` = `decision_log`/`events`의 완료 후보.

### 5.1 지표 A — 전력 부하 안정도 (INA226)

최근 `power_window_seconds`(기본 10 s) 동안의 전력 표본 `{P_i}` (모터 ON 표본만):

```
avg = mean(P_i)
span = max(P_i) − min(P_i)
V_power = span / max(avg, power_floor_w)        # 상대 변동률(무차원)
S_power = clamp(1 − V_power / power_stable_range, 0, 1)
```

- 가용 조건: `power_samples ≥ 3` **그리고** 창 표본 수 ≥ `power_min_samples`(기본 4).
- 가용하지 않으면 `S_power = None`, 게이트는 통과(폴백).
- 기본 `power_stable_range = 0.15`(15 %). 24 V·약 7 W·1 Hz 측정에서 정상 베어링/물 부하는 10 % 안쪽, 덩어리·바닥 퇴적이 있으면 20 % 이상 출렁인다는 전제의 초기값입니다. **로그 축적 후 튜닝 대상.**

### 5.2 지표 B — 상대 탁도 변화율 + 포화 방어

**B1. 기준 흔들림(baseline).** 배치 시작 후 `turb_baseline_seconds`(기본 10 s) 구간의 탁도 `max−min` = `base_range`. (이 구간은 `min_stir` 초기라 아직 후보가 나올 수 없습니다.)

```
R_now   = 최근 decision.window_seconds(10 s) 탁도 span   # 후보의 window_stats에서 그대로 얻을 수 있음
R_allow = turbidity_max_range(0.05)                      # Phase 1
        = max(0.05, turb_rel_ratio × base_range)         # Phase 2 (rel_ratio 기본 null=꺼짐)
S_turb  = clamp(1 − R_now / max(R_allow, 1e-6), 0, 1)
```

- `base_range < turb_min_baseline_v`(기본 0.02 V)이면 **교반 내내 재료가 안 들어간 것**으로 보고 재료 없음 근거로 씁니다(포화 대역이면 제외, 아래 B2).
- Phase 1에서는 `S_turb`를 **진단·기록·합성 지수용**으로만 쓰고, 후보 자체는 기존 `decision.py`의 절대 0.05가 계속 만듭니다(전시 타이밍 보존). Phase 2에서 `turb_rel_ratio`를 켜면 판정 폭 자체를 상대화합니다(7.4).

**B2. 포화 방어(필수).** 창 평균이 포화 대역이면 탁도는 판정 근거로 신뢰할 수 없습니다.

```
saturated = (saturation_side == "below" and avg_turb <= saturation_v)
         or (saturation_side == "above" and avg_turb >= saturation_v)
```

- `saturation_v`/`saturation_side`는 **현장 실측으로 부호를 확인한 뒤** 채웁니다(기본 `null` = 꺼짐). 팀 관측은 "고탁도에서 0.035 V로 바닥" → 권장 `saturation_v = 0.2`, `saturation_side = "below"`. 반대 극성이면 `saturation_v`에 실제 포화값(예: 4.8)을 넣고 `"above"`. 값 하나로 방향까지 정해지므로 두 키만 보면 됩니다.
- 포화일 때:
  - `mix_complete` 정지는 **전력 가용 + `S_power` 기준 통과**일 때만 허용(`require_power_when_saturated = true`). 전력이 없으면 정지하지 않고 계속 교반하며 `turbidity_saturated` 사유로 보류 기록.
  - `_no_material()`은 **절대 발동 금지**(진한 용액을 맑은 물로 오판하는 바로 그 경로).
- 확인 방법(리허설 전 5분): 맑은 물 1 L로 60 s 기록 → CSV의 상부 탁도 평균 기록. 이어 가루 200 g 투입 후 60 s → 값이 내려가면 `side="below"`(관측대로), 올라가면 `side="above"`. 이 두 숫자로 `clear_water_v`, `saturation_v`를 확정합니다.

### 5.3 지표 C — 온도 기반 최소 교반 시간 보정

```
effective_min_stir_s = min( min_stir_s × 1.0 + 1.5 × max(0, temp_ref_c − temp_c),
                            min_stir_s + temp_min_stir_max_extra_s )
```

- 기본: `temp_ref_c = 25.0`, `temp_min_stir_per_c = 1.5` s/°C(지욱 님 승인 문구 그대로), `temp_min_stir_max_extra_s = 30.0`.
- 30 s 기준: 22 °C → +4.5 s(34.5 s), 15 °C → +15 s(45 s), 25 °C 이상 → 30 s(변화 없음).
- 온도는 `AutoControl.temp`(USB `TempReader`)가 있으면 그 값, 없으면 **readings의 `temp_c` 최근 3개 평균**(신선도 `temp_max_age_s`=10 s 이내)을 씁니다. 둘 다 없으면 `min_stir_s` 그대로.
- `effective_min_stir_s`는 **base보다 절대 작아지지 않습니다**(30 s 하한 유지). `fixed`(작업자 판단) 모드에는 적용하지 않습니다(자동 정지 자체가 없으므로).

### 5.4 통합 지수 (Composite Mixing Index)

```
CI = 0.6 × S_turb + 0.4 × S_power        # 둘 다 있을 때
CI = S_turb                              # 전력 없을 때(가중치 재정규화)
```

가중치 0.6/0.4는 승인된 초기값입니다. `CI`는 **표시·기록·판정 근거**로 쓰고, 실제 정지 허용은 아래 게이트 AND로 결정합니다(경계값 근처에서 진동하지 않게 하기 위함). `composite_min`은 "둘 다 최소선(G2 0.4, G3 0.2)이면 0.28"로는 부족하고 한쪽이 좋으면 통과하는 선인 **0.40**을 초기값으로 둡니다(탁도 0.2 + 전력 0.7 → 0.40).

### 5.5 정지 허용 게이트 (모두 통과해야 정지)

| 게이트 | 조건 | 불통과 사유 코드 |
|---|---|---|
| G1 온도 | `elapsed ≥ effective_min_stir_s` | `temp_min_stir` |
| G2 전력 | 전력 미가용 → 통과. 가용 → `S_power ≥ power_score_min`(기본 0.4 ⇒ `V_power ≤ 0.09`) | `power_unstable` |
| G3 탁도 | `S_turb ≥ turb_score_min`(기본 0.2 ⇒ `R_now ≤ 0.04 V`) | `turbidity_not_settled` |
| G4 합성 | `CI ≥ composite_min`(기본 0.40) | `composite_low` |
| G5 포화 | 포화가 아니면 통과. 포화면 전력 가용+`S_power` 통과 필요 | `turbidity_saturated` |
| G6 안전판 | 후보 후 `fusion_max_hold_seconds`(120 s) 초과 → 게이트 우회 정지(포화+전력없음 조합 제외) | — (`fusion_timeout` 기록) |

정지 사유(`stop_reason`)는 **기존 값을 유지**합니다(`mix_complete`). 퓨전 때문에 새 정지 사유를 만들지 않습니다 → `results.REASON_TEXT`, `local_server`의 사유 매핑, 기존 테스트가 그대로 살아 있습니다.

---

## 6. 설정 키

### 6.1 `config.site.json` → `control` 블록에 추가

| 키 | 기본값 | 범위(화면) | 의미 |
|---|---|---|---|
| `min_stir_seconds` | 30.0 (mirror) | 0 ~ 600 | `decision.min_stir_seconds`를 읽어 채우는 사본. **직접 입력하지 말 것**(7.1.1) |
| `power_window_seconds` | 10.0 | 2 ~ 60 | 전력 창 길이 |
| `power_min_samples` | 4 | 2 ~ 40 | 창 표본 최소 개수 |
| `power_stable_range` | 0.15 | 0.01 ~ 2.0 | `V_power` 허용 상한 |
| `power_floor_w` | 0.5 | 0.0 ~ 50 | `avg` 0 나눗셈 방지 바닥 |
| `power_score_min` | 0.4 | 0 ~ 1 | G2 기준 |
| `power_settle_seconds` | 6.0 | 0 ~ 30 | 감속 직후 전력 게이트 유예 |
| `turb_baseline_seconds` | 10.0 | 2 ~ 60 | baseline 구간 |
| `turb_min_baseline_v` | 0.02 | 0 ~ 5 | 재료 투입 최소 흔들림 |
| `turb_rel_ratio` | null | 0.01 ~ 1.0 | Phase 2 상대 허용 비율(비우면 꺼짐) |
| `turb_score_min` | 0.2 | 0 ~ 1 | G3 기준 |
| `composite_min` | 0.40 | 0 ~ 1 | G4 기준 |
| `temp_ref_c` | 25.0 | 0 ~ 60 | 기준 수온 |
| `temp_min_stir_per_c` | 1.5 | 0 ~ 20 | °C당 추가 초 |
| `temp_min_stir_max_extra_s` | 30.0 | 0 ~ 300 | 추가 상한 |
| `temp_max_age_s` | 10.0 | 1 ~ 120 | DB 온도 신선도 |
| `saturation_v` | null | 0 ~ 12 | 포화 판정 전압(비우면 꺼짐, 실측 후 입력) |
| `saturation_side` | "below" | below/above | 포화 방향(값이 이보다 낮으면/높으면 포화) |
| `require_power_when_saturated` | true | — | 포화 시 전력 증거 요구 |
| `no_material_min_v` | null | 0 ~ 12 | 이 값 미만이면 재료 없음 금지(맑은 물 대역 하한) |
| `fusion_max_hold_seconds` | 120.0 | 5 ~ 600 | G6 안전판 |

`power_samples < 3`이면 전력 미가용 → 기존 탁도 단독 판정으로 폴백(5.1).

### 6.2 예시 블록

```json
"control": {
  "fixed_seconds": 120, "motor_rated_w": 35,
  "high_pct": 90, "cruise_pct": 50, "boost_seconds": 20,
  "max_run_seconds": 600, "stale_decision_s": 15, "after_stop_record_s": 5,
  "stop_on_unverified": true,
  "recheck_seconds": 10.0, "recheck_delta": 0.3, "restir_seconds": 20.0, "max_restirs": 2,
  "no_material_range": 0.1, "clear_water_v": null, "clear_water_margin": 0.2,
  "fixed_auto_stop": false,

  "power_window_seconds": 10.0, "power_min_samples": 4, "power_stable_range": 0.15,
  "power_floor_w": 0.5, "power_score_min": 0.4, "power_settle_seconds": 6.0,
  "turb_baseline_seconds": 10.0, "turb_min_baseline_v": 0.02, "turb_rel_ratio": null,
  "turb_score_min": 0.2, "composite_min": 0.40,
  "temp_ref_c": 25.0, "temp_min_stir_per_c": 1.5, "temp_min_stir_max_extra_s": 30.0,
  "temp_max_age_s": 10.0,
  "saturation_v": null, "saturation_side": "below", "require_power_when_saturated": true,
  "no_material_min_v": null, "fusion_max_hold_seconds": 120.0
}
```

`_note`에 "퓨전 게이트 초기값, 12/16 리허설 로그로 튜닝"을 남깁니다. `decision.thresholds_verified`는 계속 `false`(판정은 '미검증' 표시) — 이 문서는 그 플래그를 바꾸지 않습니다.

**선행(P0) 확인:** `temperature.address_zero_based`가 `null`이면 온도 지표는 영원히 꺼진 상태입니다. 12/16 전에 채우고(`30005 → 4`) `SELECT COUNT(*) FROM readings WHERE channel='temp_c' AND batch_id=…`로 30 이상인지 확인합니다. 못 채우면 G1은 자동으로 base 30 s로 폴백합니다(정상 동작).

---

## 7. 파일별 구현 명세

### 7.1 `webapp/mic/autoctl.py` (본체)

#### 7.1.1 `DEFAULT_CONTROL`에 6.1 키 추가
`DEFAULT_CONTROL`(28행)에 위 키와 기본값을 모두 넣습니다. `control_settings()`(71행)의 필터가 `DEFAULT_CONTROL`의 키만 채택하므로 **여기에 넣지 않으면 설정이 조용히 무시**됩니다. 또한 현재 예외 처리(`v is not None or k == "clear_water_v"`)를 **nullable 키 집합**으로 일반화합니다:

```python
NULLABLE_CONTROL = {"clear_water_v", "turb_rel_ratio", "saturation_v", "no_material_min_v"}
...
merged.update({k: v for k, v in block.items()
               if k in DEFAULT_CONTROL and (v is not None or k in NULLABLE_CONTROL)})
```

`control_settings` 끝에 `decision.min_stir_seconds` 사본을 채웁니다(테스트는 `{"control": {...}}`만 넘기므로 기본 30 유지):

```python
dec = (cfg or {}).get("decision") or {}
if isinstance(dec, dict) and isinstance(dec.get("min_stir_seconds"), (int, float)):
    merged["min_stir_seconds"] = float(dec["min_stir_seconds"])
```

#### 7.1.2 `BatchDb` 확장 (읽기 전용 2개)

```python
def latest_temp(self, batch_id, max_age_s=10.0, now=None):
    """readings 의 최근 temp_c 3개 평균. now 기준 max_age_s 보다 오래된 표본은 버림."""
    now = time.monotonic() if now is None else float(now)   # 주입 시계(테스트) 대응
    try:
        with closing(self._connect()) as con:
            rows = con.execute(
                "SELECT value FROM readings WHERE batch_id=? AND channel='temp_c' "
                "AND status='OK' AND value IS NOT NULL AND monotonic_s >= ? "
                "ORDER BY id DESC LIMIT 3", (batch_id, now - float(max_age_s))).fetchall()
    except sqlite3.Error:
        return None
    vals = [float(r[0]) for r in rows]
    return sum(vals) / len(vals) if vals else None

def window_stats(self, batch_id, channel, seconds, now=None):
    """최근 seconds 초 창의 min/max/avg/n (baseline 계산·기록용)."""
    now = time.monotonic() if now is None else float(now)
    try:
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT MIN(value), MAX(value), AVG(value), COUNT(*) FROM readings "
                "WHERE batch_id=? AND channel=? AND status='OK' AND value IS NOT NULL "
                "AND monotonic_s >= ?", (batch_id, channel, now - float(seconds))).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[3]:
        return None
    return {"min": float(row[0]), "max": float(row[1]), "avg": float(row[2]), "n": int(row[3])}
```

주의: `min/max`는 SQLite에서 NULL이면 `float(None)` 예외가 납니다. `row[3]` 검사를 먼저 하세요(위 코드 순서 유지).

`channel_stats()`(111행)는 **그대로 둡니다**(재확인·`_no_material`의 배치 전체 통계가 기존 의미를 유지해야 함).

#### 7.1.3 `AutoControl.reset()`에 새 상태 추가

```python
self._power_win = deque()                  # from collections import deque (autoctl.py 상단에 추가)
self._base_turb = None                     # baseline span (V)
self._base_ready = False
self._last_speed_change_t = None
self.saturated = False
self.fusion_ready_at = None
self._last_fusion_event_t = 0.0
self._last_fusion_detail = None
self._sat_logged = False
self.fusion_bypassed = False
```

`reset()`에서 초기화하므로 배치마다 깨끗합니다(기존 `reset`에서 `power_*`를 초기화하는 패턴과 동일).

#### 7.1.4 `_record_power()`에 창 누적 추가 (353행)
기존 누적 로직은 **한 줄도 바꾸지 말고** 뒤에 덧붙입니다.

```python
motor_on = (not self.stop_sent) or self.phase == "restir"
if motor_on and value is not None:
    self._power_win.append((at, float(value)))
    horizon = at - float(self.s["power_window_seconds"])
    while self._power_win and self._power_win[0][0] < horizon:
        self._power_win.popleft()
```

(`at`은 `self.power.latest()`가 돌려준 표본 시각 = `time.monotonic()`. 표본이 새로울 때만 이 함수가 진행되므로 1초당 1~2개 쌓입니다.)

#### 7.1.5 `_power_stats(now)` — 지표 A

```python
def _power_stats(self, now):
    """(S_power or None, detail dict)"""
    win = [w for (t, w) in self._power_win
           if now - float(self.s["power_window_seconds"]) <= t <= now]
    detail = {"n": len(win)}
    if self.power is None or self.power_samples < 3 or len(win) < int(self.s["power_min_samples"]):
        detail["why"] = "power_unavailable"
        return None, detail
    avg = sum(win) / len(win)
    span = max(win) - min(win)
    v = span / max(avg, float(self.s["power_floor_w"]))
    score = max(0.0, min(1.0, 1.0 - v / max(float(self.s["power_stable_range"]), 1e-6)))
    detail.update({"avg_w": round(avg, 3), "span_w": round(span, 3),
                   "var": round(v, 4), "score": round(score, 3)})
    return score, detail
```

#### 7.1.6 `_latest_temp()` — 지표 C 입력

```python
def _latest_temp(self):
    """(temp_c, source) — USB 리더 우선, 없으면 DB(temp_c). 없으면 (None, None)."""
    if self.temp is not None:
        latest = self.temp.latest()
        if latest is not None:
            return float(latest[0]), "reader"
    reader = getattr(self.db, "latest_temp", None)     # getattr 로 기존 FakeDb 호환
    if reader is not None:
        value = reader(self.batch_id, float(self.s["temp_max_age_s"]), now=self._clock())
        if value is not None:
            return float(value), "db"
    return None, None
```

`getattr` 가드가 핵심입니다. `test_autoctl.py`의 `FakeDb`는 `latest_temp`가 없어서 자동으로 폴백합니다.

```python
def _effective_min_stir(self):
    temp, source = self._latest_temp()
    base = float(self.s["min_stir_seconds"])
    if temp is None:
        return base, {"temp_c": None, "source": None, "extra_s": 0.0}
    extra = max(0.0, float(self.s["temp_ref_c"]) - temp) * float(self.s["temp_min_stir_per_c"])
    extra = min(extra, float(self.s["temp_min_stir_max_extra_s"]))
    return base + extra, {"temp_c": round(temp, 2), "source": source,
                          "extra_s": round(extra, 1), "base_s": base}
```

#### 7.1.7 `_update_baseline()` — 지표 B1
후보의 `window_stats`를 쓰므로 별도 탁도 deque가 필요 없습니다. 배치 초기 흔들림은 `elapsed < turb_baseline_seconds`인 동안(아직 후보가 나올 수 없는 `min_stir` 구간) DB에서 조회해 누적하고, 구간이 끝나면 고정합니다. **`min_stir`(30 s) 후에 "최근 N초"로 부르면 baseline이 아니라 현재 창이 되므로 반드시 구간 안에서 부를 것.**

```python
def _update_baseline(self, elapsed, cand):
    if self._base_ready:
        return
    channel = self._recheck_channel()
    st = getattr(self.db, "channel_stats_until", None)
    if st is not None and channel:
        s = st(self.batch_id, channel, float(self.s["turb_baseline_seconds"]))
    else:
        stats = getattr(self.db, "window_stats", None)
        s = stats(self.batch_id, channel, seconds=float(self.s["turb_baseline_seconds"]),
                  now=self._clock()) if (stats and channel) else None
    if s is not None:
        self._base_turb = max(self._base_turb or 0.0, float(s["max"]) - float(s["min"]))
    if elapsed >= float(self.s["turb_baseline_seconds"]):
        self._base_ready = True
```

권장: `BatchDb.channel_stats_until(batch_id, channel, until_elapsed_s)`을 추가해 `WHERE elapsed_s <= ?`로 초기 구간만 조회(구현 3줄, `channel_stats`와 동일 모양). 있으면 위 첫 경로를 씁니다.

`_update_baseline(elapsed)`는 `step()`에서 `self._record_power(seq)` 바로 뒤(아직 `return` 하기 전)에 호출합니다. 정지 후(verify/restir)에는 부를 필요 없습니다.

`S_turb`는 후보의 `cand["window_stats"]`가 주는 `{ch: {min,max,mean,n}}`을 그대로 재사용합니다(재조회 금지, 후보 시점 값이 곧 판정 값):

```python
def _turb_score(self, cand):
    ch = self._recheck_channel()
    st = (cand.get("window_stats") or {}).get(ch) if cand else None
    if not st:
        return None, {"why": "no_window_stats"}
    r_now = float(st["max"]) - float(st["min"])
    allow = self._turb_allow()
    score = max(0.0, min(1.0, 1.0 - r_now / max(allow, 1e-6)))
    return score, {"r_now": round(r_now, 4), "allow": round(allow, 4), "score": round(score, 3)}

def _turb_allow(self):
    base = self._turb_max_range()             # decision.<material>.turbidity_max_range (없으면 0.05)
    rel = self.s.get("turb_rel_ratio")
    if rel is not None and self._base_turb and self._base_turb >= float(self.s["turb_min_baseline_v"]):
        return max(base, float(rel) * self._base_turb)
    return base

def _turb_max_range(self):
    dec = self.s.get("_decision") or {}      # control_settings 가 통째로 복사해 둔 decision 블록
    block = dec.get(self.material) or {}
    value = block.get("turbidity_max_range")
    return 0.05 if value is None else float(value)
```

`control_settings()`에서 `merged["_decision"] = copy.deepcopy((cfg or {}).get("decision") or {})`을 넣어 두세요(사용자 설정 키가 아니라 접두사 `_`). 이렇게 하면 `/results`에서 `turbidity_max_range`를 바꿔도 `S_turb`가 같이 움직입니다. **0.05를 다른 곳에 하드코딩하지 마세요**(설정과 어긋남).

#### 7.1.8 `_no_material()` 보강 (264행)

기존 두 분기 앞에 차단 조건을 추가합니다(기존 로직·반환 모양 유지).

```python
avg = float(st["avg"])
if self._is_saturated(avg):
    return None                      # 진한 용액을 '맑은 물'로 오판 금지 (B2)
min_v = self.s.get("no_material_min_v")
if min_v is not None and avg < float(min_v):
    return None                      # 맑은 물 대역 하한 밖이면 재료 없음 아님
```

```python
def _is_saturated(self, avg_turb):
    value = self.s.get("saturation_v")
    if value is None or avg_turb is None:
        return False
    if self.s.get("saturation_side", "below") == "above":
        return avg_turb >= float(value)
    return avg_turb <= float(value)
```

추가로, `base_range < turb_min_baseline_v`이고 `clear_water_v`가 설정돼 있으면 기존 "clear_water" 분기가 그대로 잡습니다(변경 없음). 포화 최초 감지 시 `EV_TURBIDITY_SATURATED`를 1회 기록하세요(`self._sat_logged` 플래그).

#### 7.1.9 `step()`의 후보 분기 교체 (372행, 404~416 근처)

현재:

```python
elif cand is not None and self.mode in ("rule", "ai") and (
        cand.get("verified") or self.s["stop_on_unverified"]):
    empty = self._no_material()
    ...
```

교체:

```python
elif cand is not None and self.mode in ("rule", "ai") and (
        cand.get("verified") or self.s["stop_on_unverified"]):
    allow, fusion = self._fusion_gate(elapsed, cand)
    if not allow:
        self._log_fusion_hold(elapsed, fusion)     # 5초에 1회만 이벤트
        return None
    empty = self._no_material()
    ...
```

#### 7.1.10 `_fusion_gate(elapsed, cand)` — 게이트 본체

```python
def _turb_avg(self, cand):
    ch = self._recheck_channel()
    st = (cand.get("window_stats") or {}).get(ch) if cand and ch else None
    return None if not st else float(st["mean"])
```

`_fusion_gate` 본체는 아래와 같습니다. 게이트 평가 순서는 표(5.5)와 같고, 각 값은 사유와 함께 `detail`로 남깁니다.

```python
def _fusion_gate(self, elapsed, cand):
    eff, temp_detail = self._effective_min_stir()
    s_turb, turb_detail = self._turb_score(cand)
    s_power, power_detail = self._power_stats(self._clock())
    avg_turb = self._turb_avg(cand)          # cand window_stats 의 mean
    self.saturated = self._is_saturated(avg_turb)

    # 감속 직후(ai high→cruise)는 전력이 한 번 계단처럼 변합니다. 그 창으로 판단하면
    # 정상 감속을 '불안정'으로 오판하므로, 유예 동안은 전력을 '없는 것'과 같이 취급합니다.
    settling = (self._last_speed_change_t is not None and
                self._clock() - self._last_speed_change_t < float(self.s["power_settle_seconds"]))
    if settling:
        power_detail["settling"] = True
        s_power = None

    ci = None
    if s_turb is not None and s_power is not None:
        ci = 0.6 * s_turb + 0.4 * s_power
    elif s_turb is not None:
        ci = s_turb

    gates = []
    if elapsed < eff:
        gates.append("temp_min_stir")
    if s_power is not None and s_power < float(self.s["power_score_min"]):
        gates.append("power_unstable")
    if s_turb is not None and s_turb < float(self.s["turb_score_min"]):
        gates.append("turbidity_not_settled")
    if ci is not None and ci < float(self.s["composite_min"]):
        gates.append("composite_low")
    if self.saturated and (s_power is None or s_power < float(self.s["power_score_min"])):
        gates.append("turbidity_saturated")

    # G6 안전판: 후보 후 fusion_max_hold_seconds 초과 → 우회(포화+전력없음 조합은 예외)
    bypassed = False
    if gates and self.candidate_at is not None:
        held = elapsed - self.candidate_at
        only_saturation = set(gates) <= {"turbidity_saturated"}
        if held >= float(self.s["fusion_max_hold_seconds"]) and not only_saturation:
            bypassed = True
            self.fusion_bypassed = True
            self.db.add_event(self.batch_id, EV_FUSION_TIMEOUT, elapsed,
                              {"held_s": round(held, 1), "gates": gates})
            gates = []

    detail = {"gates": gates, "ci": None if ci is None else round(ci, 3),
              "s_turb": None if s_turb is None else round(s_turb, 3),
              "s_power": None if s_power is None else round(s_power, 3),
              "effective_min_stir_s": round(eff, 1), "bypassed": bypassed,
              "saturated": self.saturated, "temp": temp_detail, "power": power_detail,
              "turb": turb_detail}
    self._last_fusion_detail = detail          # summary().fusion.gates_held_at_stop 용
    if not gates and not bypassed and self.fusion_ready_at is None:
        self.fusion_ready_at = elapsed
        self.db.add_event(self.batch_id, EV_FUSION_READY, elapsed, detail)
    return (not gates), detail
```

`settling`일 때는 전력 게이트를 **통과**시키고(`s_power = None`) 사유 게이트를 따로 넣지 않습니다. 유예를 "차단"으로 처리하면 정상 감속 때마다 6초가 강제로 붙습니다.

새 이벤트 상수:

```python
EV_FUSION_HOLD = "fusion_hold"
EV_FUSION_READY = "fusion_ready"
EV_FUSION_TIMEOUT = "fusion_timeout"
EV_TURBIDITY_SATURATED = "turbidity_saturated"
```

`_last_speed_change_t`는 `step()`의 감속 분기(`self.slowed = True` 하는 블록)에서 `self._last_speed_change_t = now`로 기록합니다. 포화 최초 감지 시 `EV_TURBIDITY_SATURATED`를 1회 기록(`self._sat_logged` 플래그).

`_log_fusion_hold`는 `now - self._last_fusion_event_t >= 5.0`일 때만 `EV_FUSION_HOLD`를 남기고 시각을 갱신합니다(1초마다 이벤트가 쌓이면 CSV가 지저분해짐). `_last_fusion_detail`은 `reset()`에서 `None`으로 초기화하고, `summary()`가 정지 시점 값을 씁니다.

#### 7.1.11 `summary()` 확장 (436행)
기존 키는 그대로 두고 추가:

```python
"fusion": {
    "ci": ..., "s_turb": ..., "s_power": ...,
    "power_var": ..., "power_win_n": ...,
    "temp_c": ..., "temp_source": ...,
    "effective_min_stir_s": ..., "saturated": self.saturated,
    "gates_held_at_stop": (self._last_fusion_detail or {}).get("gates", []),
    "bypassed": self.fusion_bypassed,
}
```

`fusion`이 `None`/빈 dict여도 `results.list_runs`·`summary_csv`가 깨지지 않게 전부 `.get()`로 읽으세요.

### 7.2 `inductrl_stirctl/config.site.json`
6.1 표의 키를 `control`에, `_note` 한 줄("퓨전 게이트 초기값, 12/16 리허설 로그로 튜닝")을 추가합니다. **`decision` 블록은 Phase 1에서 손대지 않습니다**(0.05, null 임계값 그대로 → 판정 '미검증' 표시 유지). `validate_config`는 모르는 키를 허용하므로 통과합니다(2장 #13). 검증 테스트로 확인하세요(9.3).

### 7.3 `webapp/mic/results.py`

**(a) `SETTINGS_FIELDS`(32행)** — 6.1 중 화면에서 바꿀 값만 추가(권장: `power_stable_range`, `power_score_min`, `composite_min`, `turb_score_min`, `turb_min_baseline_v`, `turb_rel_ratio`, `saturation_v`, `no_material_min_v`, `temp_min_stir_per_c`, `temp_min_stir_max_extra_s`, `fusion_max_hold_seconds`). `saturation_side`는 문자열이라 이 구조(숫자 전용)에 맞지 않으므로 설정 파일에서만 바꿉니다.
`NULLABLE = {"turbidity_top_min","turbidity_top_max","clear_water_v"}`에 **`turb_rel_ratio`, `saturation_v`, `no_material_min_v`를 추가**해야 "비우면 꺼짐"이 됩니다.

**(b) `compare()`(130행) — 넣은 양 매칭.** 아래 순서로 바꿉니다.

1. 후보 필터는 유지하되 `solute_g` 비교를 `not in (0, None)`처럼 **None(미입력)과 0(맑은 물)을 구분**합니다. `None`은 비교에 넣되 `amount_unknown=True`로 표시.
2. `base = 최신 fixed`.
3. `rule`/`ai` 선택:
   - `base`의 `water_l`, `solute_g`가 둘 다 있고, 같은 `(water_l, solute_g)`를 가진 같은 재료·모드 실험이 있으면 **그중 최신**을 고릅니다.
   - 없으면 **최신 1건**(기존 동작)을 고르고 `amount_mismatch=True`.
4. 반환 아이템에 추가:

```python
"amount": {"water_l": base.get("water_l"), "solute_g": base.get("solute_g")},
"amount_match": {"rule": bool, "ai": bool},        # True=같은 양, False=다름
"amount_mismatch": bool,                            # 하나라도 False면 True
```

모드별 `r`에는 이미 `water_l`/`solute_g`가 들어 있으므로(109~117행) 화면에서 그대로 씁니다.

**(c) `render_page()`(424행)** — 카드 제목 밑에 `물 2.0 L · 500 g`을 작게 표시하고, `amount_mismatch`면:

```html
<p class="warn">넣은 양이 다름 — RULE 1.5 L · 400 g · AI 2.0 L · 500 g (참고용 비교)</p>
```

같은 커밋에서 `EVENT_TEXT`에도 `fusion_hold`=퓨전 보류, `fusion_ready`=퓨전 조건 충족, `fusion_timeout`=퓨전 우회 정지, `turbidity_saturated`=탁도 포화(전력으로 확인)를 추가하세요. CSV "일어난 일" 열이 이 dict를 씁니다.

`_pct()`는 그대로. CSS에 `.warn{background:#fff4e5;border-radius:8px;padding:6px 10px;font-size:13px}` 한 줄 추가.

**(d) `MATERIAL_TEXT`**에 `"caco3_bottom": "탄산칼슘(하부 탁도)"` 추가(현재 누락, 12/16 하부 탁도 대비).

**(e) CSV** — 새 컬럼은 **반드시 끝에 추가**합니다. `test_results.test_csv_is_wide_by_seq`가 머리줄 접두사를 `startswith`로 검사하므로 중간 삽입은 테스트를 깨고, 끝에 붙이면 통과합니다.
`summary_csv`에도 끝에 `혼합 지수(CI)`, `전력 변동률`, `수온(°C, 판정용)`, `최소 교반(초, 보정)` 4개를 추가(값 없으면 빈 칸). `test_csv_is_wide_by_seq`의 기대 줄 수(4)는 그대로입니다.

### 7.4 `inductrl_stirctl/inductrl/decision.py` — Phase 1에서는 **수정 금지**

Phase 1의 모든 판정 변경은 `autoctl.py`에서 끝납니다. `decision.py`는 후보 시각·임계값 의미를 그대로 두어 `test_caco3_top.py`(12.0 s 후보)·시뮬레이터·발표 스크립트가 흔들리지 않게 합니다.

**Phase 2(선택, 로그 축적 후)** — 절대 0.05 V를 상대화:

```python
# __init__
self.rel_ratio = dec.get("turbidity_max_range_rel")      # 예: 0.15, null=꺼짐
self.base = {ch: [] for ch in self.channels}             # t0 ~ t0+baseline 구간
self.base_window = float(dec.get("baseline_window_seconds", 10.0))

# _evaluate 안, 창 값 수집 직후
if self.t0 is not None and t <= self.t0 + self.base_window:
    for ch, vals in values.items():
        self.base[ch].extend(vals)                        # deque 밖으로 빠지기 전에 복사

# _threshold_failures.check() 안
span = th.get(range_key)
if span is not None and self.rel_ratio is not None and len(self.base[ch]) >= 5:
    b = max(self.base[ch]) - min(self.base[ch])
    if b > 0:
        span = max(span, self.rel_ratio * b)
```

`config.py`의 `MATERIAL_THRESHOLD_KEYS`에 `turbidity_max_range_rel`을 넣고(0 ~ 1), `config.site.json`의 `decision.caco3_top`에 `null`로 추가합니다. 이때 `_num(..., 0)`이 음수를 막아 줍니다. Phase 2를 하더라도 `turbidity_max_range`(0.05)는 **하한**으로 남겨 아주 작은 배치에서 너무 일찍 멈추지 않게 합니다.

### 7.5 `webapp/mic/local_server.py`

- 이벤트 한글 매핑 `LABELS`(245행 근처)에 추가:
  `"fusion_hold": "퓨전 보류", "fusion_ready": "퓨전 조건 충족", "fusion_timeout": "퓨전 우회 정지", "turbidity_saturated": "탁도 포화(전력으로 확인)"`
- `/api/results`(508행)는 `results.compare()`를 그대로 내보내므로 (b) 필드가 자동 노출됩니다. 별도 수정 불필요.
- `stop_requested` 사유 매핑(289행 근처)·`DISPLAY_CHANNELS`는 변경 없음.
- 선택: `/api/live`의 `latest`에 `temp_c`/`power_w`가 이미 있으므로 화면에 "퓨전 CI"를 띄우려면 `run_summary.fusion`을 읽는 쪽(`webapp/public/runview.js`)에서 꺼내면 됩니다. 전시 화면 수정은 이번 범위 밖(시간 되면).

---

## 8. 이벤트·요약 스키마 (한눈에)

| 종류 | 시점 | detail 핵심 키 |
|---|---|---|
| `fusion_hold` | 후보 후 게이트 불통과(5초에 1회) | `gates[]`, `ci`, `s_turb`, `s_power`, `effective_min_stir_s`, `saturated`, `power{var,n,avg_w}` |
| `fusion_ready` | 처음 모든 게이트 통과 | 위와 동일 |
| `turbidity_saturated` | 포화 최초 감지(1회) | `avg`, `saturation_v`, `side` |
| `fusion_timeout` | 안전판 우회 | `held_s`, `gates[]` |
| `run_summary.fusion` | 배치 종료 | 7.1.11 |

CSV(`/api/csv`)의 "일어난 일" 열은 `EVENT_TEXT` 기반이므로, `results.EVENT_TEXT`에도 위 4개를 한글로 추가하세요(없으면 그 줄만 표시가 빠짐).

---

## 9. 테스트 명세

기존 60 + 177개가 계속 통과해야 하고, 아래를 추가합니다. 하드웨어·시간 의존 없이 `Clock`/`FakeDb` 패턴(`test_autoctl.py`의 `build()`, `advance()`)을 그대로 쓰세요.

### 9.1 `webapp/mic/tests/test_autoctl.py`

먼저 `FakeDb`에 `latest_temp`(기본 `None`), `window_stats`(기본 `None`), `channel_stats_until`(기본 `None`)를 **옵션 메서드로 추가**합니다(없어도 동작해야 하므로 `build()` 경로는 그대로).

1. `test_power_unstable_blocks_stop_until_stable`
   `FakePower`(`latest()`가 표본을 돌려주고 `power_samples`를 늘리는 가짜)로 10초 창에 `[6.0, 7.9, 6.1, 7.8]` → `V_power≈0.29` → 후보가 떠도 `pwm.stops == 0`, 이벤트 `fusion_hold`에 `power_unstable`. 이어서 `[7.0, 7.05, 6.98, 7.02]`로 안정되면 정지 1회.
   (가짜는 `AutoControl._clock`과 같은 시계를 써야 창이 맞습니다. `latest()`가 `(value, clock(), raw)`를 돌려주게 만드세요.)
2. `test_power_missing_falls_back_to_turbidity_only`
   `power=None` → 후보 1초 뒤 정지(기존 `test_rule_runs_selected_speed_then_stops_on_complete`와 같은 결과). `summary()["fusion"]["s_power"] is None`.
3. `test_power_settling_after_speed_change_passes_power_gate`
   `ai` 모드, 20초에 감속 → 곧바로 후보가 떠도 전력 변동으로 막지 않고(정지 1회), `run_summary.fusion.power`의 `settling is True`. 6초 뒤에는 `settling`이 사라짐.
4. `test_low_temp_extends_min_stir`
   `min_stir_seconds=30`, `temp=15.0` → `effective=45`. 후보를 32초에 띄우면 45초까지 정지 없음, 45초 이후 정지. `fusion_ready`의 `effective_min_stir_s == 45.0`.
5. `test_high_temp_no_extension`
   `temp=26.0` → 30초에 그대로 정지.
6. `test_temp_from_db_when_reader_missing`
   `control.temp = None`, `FakeDb.latest_temp = lambda b, a, now=None: 20.0` → `extra=7.5`, `temp_source=="db"`. `latest_temp`가 없는 FakeDb에서는 30초(폴백) — `getattr` 가드 검증.
7. `test_saturated_turbidity_requires_power`
   `saturation_v=0.2, saturation_side="below"`, 후보 `window_stats={"turbidity_top":{"min":0.035,"max":0.042,"mean":0.038,"n":9}}`, 전력 불안정 → `turbidity_saturated` 보류. 전력 안정되면 정지.
8. `test_saturated_without_power_never_stops_by_candidate`
   같은 조건 + `power=None` → 후보로는 절대 정지 안 함(`fusion_timeout` 예외 조합). `max_run_time`까지 가는지 확인(300초 설정).
9. `test_no_material_blocked_in_saturation_band`
   `channel_stats`가 `{"min":0.030,"max":0.040,"avg":0.035,"n":30}`, `saturation_v=0.2`, `no_material_range=0.1` → `stop_reason`이 `no_material`이 **아님**(전력 안정 시 `mix_complete`).
10. `test_no_material_min_v_guard`
    `no_material_min_v=1.0`, `avg=0.5`, `spread=0.01`, clear 없음 → 재료 없음 아님. `avg=3.0`이면 재료 없음.
11. `test_fusion_timeout_bypasses_gate`
    `fusion_max_hold_seconds=10`, 전력 계속 불안정 → 10초 뒤 `fusion_timeout` + 정지 1회.
12. `test_summary_carries_fusion_block`
    정지 후 `run_summary.fusion`에 `ci`, `power_var`, `temp_c`, `effective_min_stir_s`, `bypassed` 키가 있고 `bypassed is False`.

### 9.2 `webapp/mic/tests/test_results.py`

1. `test_compare_prefers_matching_amounts`
   같은 재료·모드에서 `(1.0 L, 200 g)` 최신 1건 + `(2.0 L, 400 g)` 직전 1건, base fixed `(2.0 L, 400 g)` → rule은 **양이 같은 직전 건** 선택.
2. `test_compare_flags_amount_mismatch`
   양이 같은 건이 없으면 최신 건 선택 + `amount_mismatch is True`.
3. `test_compare_keeps_latest_when_amounts_unknown`
   `solute_g is None`(미입력)인데 base와 양 미상 → 최신 선택 + `amount_unknown` 처리(예외 없음).
4. `test_page_shows_amount_warning`
   `render_page` 결과에 `"넣은 양이 다름"` 문자열 포함.
5. `test_summary_csv_has_fusion_columns`
   머리줄이 `"혼합 지수(CI)"`로 끝나는지(끝에 추가 규칙 검증).

### 9.3 `inductrl_stirctl/tests/`

1. `test_config_fusion.py`(신규)
   - `config.site.json`을 읽어 `validate_config(cfg) == []` (6.1 키를 넣어도 검증 통과).
   - `control_settings(cfg)["power_stable_range"] == 0.15`, `["min_stir_seconds"] == cfg["decision"]["min_stir_seconds"]`.
   - `control_settings({"control": {"power_stable_range": None}})` → 기본값 유지(널 필터가 None을 흘리지 않음). `clear_water_v: None`은 통과.
2. `test_caco3_top.py`(추가)
   - `test_candidate_timing_unchanged_with_fusion_keys`: 6.1 키가 들어간 cfg에서도 기존 `_run_top` 후보 시각이 **12.0 s 그대로**(Phase 1에서 `decision.py`를 안 건드렸다는 회귀 가드).
   - `test_relative_range_off_by_default`: `turbidity_max_range_rel`이 `null`이면 기존 결과와 동일.

### 9.4 실행 명령과 기대값

```bash
cd <저장소 루트>            # 예: /home/<user>/induCTRL (start.sh 가 있는 곳)
python3 -m unittest discover -s webapp/mic/tests
PYTHONPATH=inductrl_stirctl python3 -m unittest discover -s inductrl_stirctl/tests
```

- 기준선: `webapp/mic` **60 OK**, `inductrl_stirctl` **177 OK (skipped=2)**.
- 목표: `60 + 17` OK / `177 + 4` OK. 실패가 있으면 기존 테스트를 고치지 말고 **새 코드 쪽을 고칩니다**(기존 테스트는 12/17 전시 동작의 회귀 기준).

---

## 10. 수동 검증(리허설 시나리오, 12/16)

1. `sh demo.sh`(가짜 ADAM) 또는 `--no-motor`로 띄워 `/results`가 정상 렌더되는지(새 설정 필드·빈 값 포함).
2. 실물: `sh start.sh` → `/`에서 시작 → `/results` CSV에서
   - `power_w` 행이 1초 간격으로 쌓이고, `run_summary`에 `fusion.power_var`, `fusion.ci`가 있는지.
   - `temp_c` 행이 30개 이상(온도 주소 채운 경우). 없으면 7.2 P0 확인.
3. 맑은 물 1회(60초): `no_material`이 뜨는지 + CSV에서 맑은 물 평균 V 확인 → `/results`의 "맑은 물 기준으로" 버튼으로 `clear_water_v` 저장.
4. 탄산칼슘 200 g 1회: 후보 시각, `fusion_hold` 사유가 몇 초간 떴는지, 정지 사유가 `mix_complete`인지.
5. 같은 조건 `RUNNING` ↔ `RULE` 한 쌍: `/results` 카드에 "물·용질"이 같이 보이고, 양이 다르면 경고가 뜨는지.

로그를 `SENSOR_FUSION_TUNING.md`(별도 파일, 선택)로 남기면 발표 자료에 "가중치 튜닝 근거"로 쓸 수 있습니다.

---

## 11. 확장 포인트 (12/16 센서 도착 후)

**(1) 하부 탁도 SEN0189 추가** — `channels.turbidity_bottom`의 `address_zero_based`(AI_1 → 1), `register_type/input`, `float32/big`, `mapping_verified=true`를 채우면 채널이 살아납니다. 판정은 재료를 `caco3_top` → `caco3`로 바꾸고 `decision.caco3.top_bottom_max_diff`(예: 0.05)를 실측 후 채웁니다. 이때 `MATERIAL_CHANNELS["caco3"]`가 이미 `(top, bottom)`이고 `_threshold_failures`의 `top_bottom_diff` 분기가 그대로 동작합니다(코드 수정 불필요). CSV에 `turbidity_bottom` 컬럼을 **끝에** 추가(`CSV_CHANNELS`·`CSV_HEADERS`), `DISPLAY_CHANNELS`·`READING_CHANNELS`는 이미 포함.

**(2) 절연 TDS DFR0504 추가** — 새 채널 이름을 `tds`로 잡을 경우 손대는 곳(빠짐없이):
- `models.py`: `CH_TDS = "tds"`, `ANALOG_CHANNELS`에 추가(`ALL_CHANNELS` 자동 포함). `config.validate_config`가 `ALL_CHANNELS`를 순회하므로 **config에 `channels.tds` 블록이 반드시 필요**해집니다.
- `models.MATERIAL_CHANNELS`: 소금물을 `(conductivity, tds)`로 확장하거나 새 재료 `saltwater_tds` 등록. `config.MATERIAL_THRESHOLD_KEYS`·`_validate_decision`의 `pairs`에도 새 임계 키를 넣어야 검증이 통과합니다.
- `decision._threshold_failures`: `saltwater` 분기에 `tds` 범위 + `|cond − tds|` 차이 조건 추가(하부 탁도 `top_bottom_diff`와 같은 패턴).
- `results.CSV_CHANNELS`/`CSV_HEADERS`, `local_server.DISPLAY_CHANNELS`/`STAT_CHANNELS`/`READING_CHANNELS`, `autoctl.RECHECK_CHANNEL`.
- 퓨전 관점: `tds`는 `saltwater`의 두 번째 근거이므로 지표 B(상대 변화)·G3 계산에서 `_recheck_channel()` 대신 **재료별 "주 판정 채널 + 보조 채널" 목록**으로 일반화하면 됩니다(`RECHECK_CHANNEL`을 `JUDGE_CHANNELS = {"saltwater": ("conductivity","tds"), ...}`로 바꾸고 `_turb_score`가 채널별 S를 평균). 지금은 단일 채널 가정으로 구현하고 12/16 이후 확장.

**(3) 상단 탁도 ADAM 채널** — 지금 `caco3_top`이 상부만 쓰므로, 하부가 들어와도 `caco3`(둘 다)와 `caco3_top`(상부만) 두 재료를 유지해 화면에서 선택하게 두는 편이 안전합니다. `results.compare()` 재료 목록에 `caco3_bottom`도 추가(현재 누락, `MATERIAL_TEXT` 보완).

---

## 12. 위험과 롤백

| 위험 | 대응 |
|---|---|
| 전력 임계값이 너무 엄격해 후보 후 계속 교반 → `max_run_time`까지 | G6 `fusion_max_hold_seconds`(120 s) 우회 + `fusion_timeout` 이벤트. 리허설 로그의 `power.var` 분포를 보고 `power_stable_range` 조정 |
| 전력 표본이 늦게 쌓여 초반 게이트가 열려 있음 | 가용 조건(`power_samples≥3`, 창 표본≥4)으로 자동 폴백. 후보 최소 시각이 `min_stir` 30 s라 실제로는 표본 30개 이상 |
| 온도 주소가 비어 G1이 무력 | `_latest_temp()`가 `None` → base 30 s(현행과 동일). 온도 없음이 정지 타이밍을 바꾸지 않음 |
| 포화 부호가 반대(고탁도에서 전압 상승) | `saturation_side="above"` + 실측 포화값으로 뒤집기. 기본은 `null`(꺼짐)이라 잘못 켜지 않으면 무해 |
| `_no_material` 오판이 남아 진한 용액을 "맑은 물"로 정지 | B2 차단(7.1.8) + `no_material_min_v`. 리허설 3번(맑은 물)으로 `clear_water_v` 확정 |
| 새 설정 키가 조용히 무시됨 | `DEFAULT_CONTROL` + `NULLABLE_CONTROL` 등록을 체크리스트에서 확인, 9.3-1 테스트가 잡음 |
| 결과 화면/CSV 깨짐 | CSV는 끝에만 추가, `run_summary.fusion`은 `.get()` 접근, `render_page` 기존 문자열 유지(테스트 `test_page_renders`의 `"50.0% 절약"` 그대로) |
| 롤백 | `control.saturation_v=null`, `turb_rel_ratio=null`, `require_power_when_saturated=false`만으로 퓨전 게이트가 사실상 현행 동작. 코드 롤백은 단일 커밋 revert로 가능하게 **7.1 변경을 한 커밋**에 모을 것 |

---

## 13. 클로드 작업 체크리스트

커밋은 아래 4개로 쪼개면 리뷰·롤백이 쉽습니다.

- [ ] **C1 (설정·기반)** `autoctl.py`: `DEFAULT_CONTROL` 확장, `NULLABLE_CONTROL`, `control_settings`의 `min_stir_seconds` 사본, `BatchDb.latest_temp`/`window_stats`/`channel_stats_until`, 새 이벤트 상수. `config.site.json` control 블록. → `test_config_fusion.py`
- [ ] **C2 (지표·게이트)** `AutoControl`: `_power_win`, `_power_stats`, `_latest_temp`, `_effective_min_stir`, `_update_baseline`, `_turb_score`, `_is_saturated`, `_fusion_gate`, `step()` 후보 분기, `_no_material` 가드, `summary().fusion`. → `test_autoctl.py` 12개
- [ ] **C3 (결과 비교)** `results.compare()` 양 매칭·플래그, `render_page` 경고, `MATERIAL_TEXT`, `SETTINGS_FIELDS`/`NULLABLE`, CSV 끝 컬럼, `local_server.LABELS`, `results.EVENT_TEXT`. → `test_results.py` 5개
- [ ] **C4 (문서)** `SENSOR_FUSION_SPEC.md` ↔ 실제 값 동기화, `RUN_MIC.md`에 "퓨전 설정" 한 절(온도 주소 채우기 포함).

각 단계 끝에서:

```bash
python3 -m unittest discover -s webapp/mic/tests
PYTHONPATH=inductrl_stirctl python3 -m unittest discover -s inductrl_stirctl/tests
```

- [ ] 기존 60 / 177개 유지 + 신규 통과
- [ ] `sh demo.sh`로 `/results` 렌더·설정 저장 확인
- [ ] 7.2 P0(온도 주소) 확인 결과를 커밋 메시지나 PR 본문에 남김
- [ ] 기본값으로도 "전력·온도 없음 → 현행과 동일 정지"가 성립하는지 9.1-2로 확인

### 하지 말 것
- `decision.py` 판정 로직·후보 시각 변경(Phase 1). 임계값 `turbidity_max_range` 0.05, `null` 임계값 유지.
- `stop_reason` 문자열 추가/변경(발표 스크립트·기존 테스트·CSV 매핑이 물려 있음).
- 기존 테스트 수정으로 통과시키기(신규 테스트만 추가).
- `motor_rated_w`·`fixed_seconds`·`max_run_seconds` 등 전시 확정값 변경.
- `thresholds_verified`를 `true`로 바꾸기(실측 검증 전까지 '미검증 판정' 표시 유지).

---

## 14. 가정과 확인 필요 (Claude가 현장에 물어볼 것)

1. **탁도 극성**: "고탁도 → 저전압(0.035 V 포화)"은 팀 관측입니다. 10장 3·4번으로 부호를 확정하고 `saturation_side`를 정하세요. 반대면 `saturation_side="above"` + 실측 포화 전압.
2. **온도 경로**: `config.site.json`의 `temperature.address_zero_based`가 `null`이면 온도는 지금 판정에 쓸 수 없습니다. ADAM `30005`는 `4`로 넣습니다(3xxxx는 30001을 뺀다). USB(ESP32) 경로를 쓰려면 `temperature.source`를 `usb`, `port`를 `auto`로 두어야 `TempReader`가 생깁니다.
3. **전력 임계값**: `0.15`(15 %)는 초기 제안입니다. 첫 실측 3회의 `run_summary.fusion.power_var`와 CSV의 `power_w` 흔들림을 보고 확정합니다. FIXED(작업자 판단) 실험은 자동 정지가 없어도 `power_var`가 요약에 남으므로 좋은 기준선이 됩니다.
4. **가중치**: 0.6/0.4는 지욱 님 승인값입니다. 실측 후에도 발표 자료와 숫자가 어긋나지 않게, 바꿀 경우 `run_summary.fusion`에 가중치도 함께 기록하세요.
