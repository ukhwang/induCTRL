/**
 * '센서 테스트'(#sensors) 화면의 채널 정의와 수신 상태 판정.
 *
 * DOM 을 쓰지 않는 순수 모듈이라 Node 테스트(webapp/test/sensors.test.mjs)에서
 * 같은 규칙을 검증합니다. 2026-12-10 결정에 따라 하부 탁도는 빼고
 * **상부 탁도 1채널**(ADAM AI0)만 표시합니다. 백엔드는 예전 기록을 위해 `turbidity_top` 과
 * `turbidity_bottom` 을 모두 내려줄 수 있어서, 탁도 카드는 상부 값을 우선 쓰고
 * 상부 기록이 없는 예전 배치에서는 하부 값으로 대신합니다.
 */

/** 정상: 2초 이내 수신. */
export const NORMAL_MS = 2000;
/** 지연: 2초 초과 ~ 5초 이내. 5초를 넘으면 끊김. */
export const DELAYED_MS = 5000;

/**
 * 5칸: 상부 탁도 · 전도도 · 모터(DO0 켜짐/꺼짐) · 온도 · 전력(준비 중).
 * RPM 센서는 없어 모터 칸은 MIC 가 보낸 DO0 명령 상태를 보여 줍니다. `keys` 는 같은 값을 내려주는 API 필드 후보(앞이 우선).
 * `path` 는 현장 배선에서 값을 가져오는 지점, `range` 는 정상 범위 메모입니다.
 */
export const SENSOR_CHANNELS = [
  {
    key: 'turbidity',
    label: '상부 탁도',
    unit: 'V',
    precision: 2,
    path: 'ADAM AI0',
    wiring: '센서 OUT → 0+ · 센서 GND → 0−',
    keys: ['turbidity_top', 'turbidity_bottom'],
    range: '센서 전압 · 10초 흔들림 0.05 V 이하면 다 섞임',
  },
  {
    key: 'conductivity',
    label: '전도도 (EC)',
    unit: 'V',
    precision: 2,
    path: 'ADAM AI2',
    wiring: '센서 OUT → 2+ · 센서 GND → 2−',
    keys: ['conductivity'],
    range: '센서 전압 · 10초 흔들림 0.05 V 이하면 다 섞임',
  },
  {
    key: 'motor',
    label: '모터',
    unit: '',
    precision: 0,
    path: 'ADAM DO0',
    wiring: 'DO0 → 릴레이(R1T) → 모터 12V',
    keys: ['motor_on'],
    text: { 0: '꺼짐', 1: '켜짐' },
    range: 'MIC 가 보낸 켜기/끄기 명령',
  },
  {
    key: 'temp_c',
    label: '용액 온도',
    unit: '°C',
    precision: 1,
    path: 'ADAM (ESP32)',
    wiring: 'DS18B20 → ESP32 → ADAM USB · EdgeLink 태그 tempsensor:temperature',
    keys: ['temp_c'],
    range: '정상 범위 미설정',
  },
  {
    key: 'power_w',
    label: '모터 전력',
    unit: 'W',
    precision: 2,
    path: 'Arduino USB',
    wiring: 'INA226 → 아두이노 → MIC USB (교반 중에만 기록)',
    keys: ['power_w'],
    range: '아두이노 시리얼 줄에서 W 값을 읽음',
  },
];

/** 수집기(inductrl_stirctl)가 남기는 읽기 상태 코드 → 표시 문구와 기본 단계. */
export const READ_STATUS = {
  READ_ERROR: ['읽기 오류', 'down'],
  SKIPPED_BUDGET: ['수집 주기 초과', 'delayed'],
  UNMAPPED: ['주소 미설정', 'waiting'],
  DECODE_ERROR: ['값 해석 오류', 'down'],
  OUT_OF_RANGE: ['측정 범위 초과', 'down'],
  STALE: ['갱신 지연', 'delayed'],
  COUNTER_RESET: ['회전 카운터 초기화', 'delayed'],
  COUNTER_GAP: ['펄스 수신 누락', 'delayed'],
  INSUFFICIENT_WINDOW: ['펄스 수집 중', 'waiting'],
  ENDPOINT_INVALID: ['펄스 값 확인 필요', 'down'],
  RPM_UNCONFIGURED: ['RPM 설정 필요', 'waiting'],
};

export const STATE_LABELS = { ok: '정상', delayed: '지연', down: '끊김', waiting: '대기' };

/** `방금 전` · `3초 전` · `12분 전` 처럼 지난 시간을 짧게 씁니다. */
export function relativeAge(ms) {
  if (!Number.isFinite(ms) || ms < 0) return '—';
  if (ms < 1000) return '방금 전';
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return `${seconds}초 전`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}분 전`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}시간 전`;
  return `${Math.floor(hours / 24)}일 전`;
}

/**
 * 채널에 해당하는 최신 기록을 고릅니다. 상부 탁도가 없으면 (예전) 하부 탁도로 대신하고,
 * 어느 필드에서 읽었는지(`field`)를 함께 돌려줍니다.
 */
export function pickReading(channel, latest) {
  for (const field of channel.keys) {
    const reading = latest?.[field];
    if (reading) return { field, reading, aliased: field !== channel.keys[0] };
  }
  return { field: null, reading: null, aliased: false };
}

/**
 * 한 채널의 표시 상태를 판정합니다.
 *
 *  · 대기  — 수신 이력 없음, 또는 아직 값을 만들지 못한 상태(주소 미설정 등)
 *  · 정상  — 2초 이내 수신
 *  · 지연  — 2초 초과 5초 이내, 또는 수집기가 지연으로 표시한 상태
 *  · 끊김  — 5초 초과, 또는 읽기·해석 오류
 *
 * @returns {{state: string, label: string, memo: string, ageMs: number|null, stale: boolean}}
 */
export function sensorState({ reading, now, running = true }) {
  const base = { state: 'waiting', label: STATE_LABELS.waiting, memo: '수신 이력 없음', ageMs: null, stale: true };
  if (!reading) return base;

  const status = READ_STATUS[reading.status];
  if (status && status[1] !== 'ok') {
    const [text, state] = status;
    return { state, label: STATE_LABELS[state], memo: `${text} (${reading.status})`, ageMs: null, stale: state !== 'delayed' };
  }

  const value = reading.value;
  if (!Number.isFinite(value)) {
    return { state: 'down', label: STATE_LABELS.down, memo: '유효한 측정값 없음', ageMs: null, stale: true };
  }

  const stamp = Date.parse(reading.collected_at_utc);
  if (!Number.isFinite(stamp)) {
    return { state: 'waiting', label: STATE_LABELS.waiting, memo: '수신 시각 기록 없음', ageMs: null, stale: true };
  }

  const ageMs = Math.max(0, now - stamp);
  const age = relativeAge(ageMs);
  const suffix = running ? '' : '교반 종료 · ';
  if (ageMs <= NORMAL_MS) return { state: 'ok', label: STATE_LABELS.ok, memo: `2초 이내 수신${running ? '' : ' · 교반 종료 후'}`, ageMs, stale: false };
  if (ageMs <= DELAYED_MS) return { state: 'delayed', label: STATE_LABELS.delayed, memo: `${suffix}${age} 수신`, ageMs, stale: false };
  return { state: 'down', label: STATE_LABELS.down, memo: `${suffix}${age}부터 수신 없음`, ageMs, stale: true };
}

/** 카드 하단 메모: 정상 범위와 현재 판정 사유를 한 줄로 붙입니다. */
export function sensorMemo(channel, state) {
  return `${channel.range} · ${state.memo}`;
}
