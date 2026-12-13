/**
 * 파생 지표 (화면 표시용 · 순수 함수). 백엔드 퓨전 판정(webapp/mic/autoctl.py)과 같은 생각을 따릅니다.
 *
 *   안정 지수 (Stability Index, 0~100%)
 *     = min( 0.6 × 상부 탁도 안정도 + 0.4 × 전력 변동 안정도 , 온도 보정 최소 교반 달성률 )
 *     (실제 정지 판정과 같은 0.6:0.4. 시간은 상한: 25°C 아래 1°C 당 최소 시간 +1.5초, 최대 +30초)
 *     값이 없는 센서(전도도 미연결, 전력·온도 미수신)는 빼고 나머지 가중치로 다시 나눕니다.
 *     탁도가 포화 대역(0.2 V 이하, 바닥 0.035 V)이면 '흔들림 없음'을 '다 섞임'으로 믿지 않고 탁도 항목을 뺍니다.
 *
 *   에너지 효율 (Wh / 100 g) = 누적 사용 전력량(Wh) × 100 / 넣은 가루(g)
 *
 * 숫자는 화면 설명용입니다. 실제 정지는 MIC 의 판정 엔진 + 퓨전 게이트가 결정합니다.
 */

export const MI_DEFAULTS = Object.freeze({
  windowS: 10,
  turbAllowV: 0.05,       // decision.caco3_top.turbidity_max_range
  saturationV: 0.2,       // 이 값 이하면 탁도 센서 포화(고탁도 → 0.035 V 바닥)
  powerStableRange: 0.15,
  powerFloorW: 0.5,       // 이보다 작으면 모터 꺼짐(대기 전류)으로 봄
  powerMinSamples: 4,
  minStirS: 30,
  tempRefC: 25,
  tempPerC: 1.5,
  tempMaxExtraS: 30,
  weights: Object.freeze({ turb: 0.6, power: 0.4 }),   // 실제 정지 판정(퓨전 게이트)과 같은 비율
  smoothS: 8,             // 화면 값 = 최근 8초 안정 지수 평균(튐 줄이기)
  powerSettleS: 6,        // 모터가 켜지고 이 시간 동안의 전력은 안 봄(돌기 시작할 때 출렁임)
  turbSettleS: 3,         // 다시 켜고 이 시간 동안의 탁도는 안 봄
});

/** 튀는 값 1개는 무시하는 흔들림: 표본 5개 이상이면 (두 번째로 큰 값 − 두 번째로 작은 값). */
export function trimmedRange(values) {
  const v = values.filter((x) => typeof x === 'number' && Number.isFinite(x)).sort((a, b) => a - b);
  if (v.length < 2) return 0;
  return v.length >= 5 ? v[v.length - 2] - v[1] : v[v.length - 1] - v[0];
}

/**
 * 모터가 꺼져 있던 구간 [[멈춘 시각, 다시 켠 시각]]. PAUSE→다시 시작, 자동 정지(확인)→다시 교반.
 * 아직 꺼져 있으면 끝 = endS.
 */
export function offIntervals(events, endS = Infinity) {
  const out = [];
  let start = null;
  for (const e of events ?? []) {
    const t = Number(e.elapsed_s);
    if (!Number.isFinite(t)) continue;
    if ((e.code === 'paused' || e.code === 'recheck_started') && start === null) start = t;
    else if ((e.code === 'resumed' || e.code === 'restir_started') && start !== null) {
      out.push([start, Math.max(start, t)]);
      start = null;
    }
  }
  if (start !== null) out.push([start, Math.max(start, endS)]);
  return out;
}

/** 데이터 끊김 구간 [[끊긴 시각, 다시 들어온 시각]] (ADAM 응답 없음). 아직 끊겨 있으면 끝 = endS. */
export function gapIntervals(events, endS = Infinity) {
  const out = [];
  let start = null;
  for (const e of events ?? []) {
    const t = Number(e.elapsed_s);
    if (!Number.isFinite(t)) continue;
    if (e.code === 'sensor_stale_warn' && start === null) start = t;
    else if (e.code === 'sensor_back' && start !== null) {
      out.push([start, Math.max(start, t)]);
      start = null;
    }
  }
  if (start !== null) out.push([start, Math.max(start, endS)]);
  return out;
}

const inOff = (t, offs) => (offs ?? []).some(([a, b]) => t > a && t <= b);

/** 경과 시간 → 모터가 켜져 있던 시간(꺼진 구간 뺌). */
export function onTimeAt(t, offs) {
  let off = 0;
  for (const [a, b] of offs ?? []) {
    if (t >= b) off += b - a;
    else if (t > a) off += t - a;
  }
  return Math.max(0, t - off);
}

/** 꺼진 구간과, 다시 켠 직후 settleS 초(처음 시작 포함)를 뺀 표본만. */
function onlySteady(points, offs, settleS) {
  const starts = [0, ...(offs ?? []).map(([, b]) => b)];
  return (points ?? []).filter(([t]) => !inOff(t, offs) && !starts.some((b) => t > b - 1e-9 && t < b + settleS));
}

const clamp01 = (v) => Math.max(0, Math.min(1, v));
const finite = (v) => typeof v === 'number' && Number.isFinite(v);

/** [t, v] 목록에서 (t − windowS, t] 구간만. */
export function windowOf(points, t, windowS) {
  const out = [];
  for (const p of points ?? []) {
    if (p[0] > t - windowS && p[0] <= t + 1e-9 && finite(p[1])) out.push(p);
  }
  return out;
}

/** 상부 탁도 안정도. 표본 3개 미만이면 score null. 포화면 saturated=true, score null. */
export function turbidityStability(points, t, opts = {}) {
  const o = { ...MI_DEFAULTS, ...opts };
  const win = windowOf(points, t, o.windowS);
  if (win.length < 3) return { score: null, saturated: false, range: null, mean: null };
  let sum = 0;
  for (const [, v] of win) sum += v;
  const mean = sum / win.length;
  const range = trimmedRange(win.map(([, v]) => v));
  if (finite(o.saturationV) && mean <= o.saturationV) return { score: null, saturated: true, range, mean };
  return { score: clamp01(1 - range / Math.max(o.turbAllowV, 1e-6)), saturated: false, range, mean };
}

/** 전력 변동 안정도. 모터가 켜진 표본(powerFloorW 초과)만, powerMinSamples 미만이면 null. */
export function powerStability(points, t, opts = {}) {
  const o = { ...MI_DEFAULTS, ...opts };
  const win = windowOf(points, t, o.windowS).filter(([, v]) => v > o.powerFloorW);
  if (win.length < o.powerMinSamples) return { score: null, variation: null, avg: null };
  let sum = 0;
  for (const [, v] of win) sum += v;
  const avg = sum / win.length;
  const variation = trimmedRange(win.map(([, v]) => v)) / Math.max(avg, o.powerFloorW);
  return { score: clamp01(1 - variation / Math.max(o.powerStableRange, 1e-6)), variation, avg };
}

/** 온도 보정 최소 교반 시간과 달성률. 온도를 모르면 기본 최소 시간. */
export function minStirProgress(elapsedS, tempC, opts = {}) {
  const o = { ...MI_DEFAULTS, ...opts };
  const extra = finite(tempC) ? Math.min(Math.max(0, o.tempRefC - tempC) * o.tempPerC, o.tempMaxExtraS) : 0;
  const effectiveS = o.minStirS + extra;
  const score = effectiveS > 0 ? clamp01((finite(elapsedS) ? elapsedS : 0) / effectiveS) : 1;
  return { score, effectiveS, extraS: extra };
}

/**
 * 안정 지수 0~100 % = min( 0.6 × 탁도 안정 + 0.4 × 전력 안정 ,  최소 교반 달성률 ).
 * 안정도는 실제 정지 판정과 같은 식(센서가 없으면 있는 것만으로 다시 나눔), 시간은 더하지 않고 '상한'으로만 씀:
 * 최소 교반 시간(수온 보정)의 절반이 지났으면 지수는 최대 50 %. 탁도·전력 둘 다 없으면 null.
 */
export function mixingIndex({ turb = null, power = null, time = null } = {}, weights = MI_DEFAULTS.weights) {
  let wsum = 0; let acc = 0;
  for (const [key, value] of [['turb', turb], ['power', power]]) {
    if (!finite(value)) continue;
    wsum += weights[key];
    acc += weights[key] * clamp01(value);
  }
  if (wsum <= 0) return null;
  const cap = finite(time) ? clamp01(time) : 1;
  return Math.round(Math.min(acc / wsum, cap) * 1000) / 10;
}

const lastBefore = (points, t) => {
  let found = null;
  for (const p of points ?? []) { if (p[0] <= t + 1e-9) found = p; else break; }
  return found ? found[1] : null;
};

/** 모터가 켜져 있던 시간 축으로 옮김: 멈춘 구간을 건너뛰어, 다시 켠 직후에도 '최근 10초 돌던 동안' 을 봄. */
const toOnAxis = (points, offs) => (offs?.length ? points.map(([t, v]) => [onTimeAt(t, offs), v]) : points);

/** 도달률 % = (맹물 V − 지금 V) ÷ (맹물 V − 기준 V) × 100. 계산할 수 없으면 null. */
export function reachRate(nowV, clearV, refV) {
  if (!finite(nowV) || !finite(clearV) || !finite(refV) || Math.abs(clearV - refV) < 1e-6) return null;
  return ((clearV - nowV) / (clearV - refV)) * 100;
}

function rawAt(series, t, o, offs) {
  const tOn = onTimeAt(t, offs);
  const turbPts = toOnAxis(onlySteady(series.turb, offs, o.turbSettleS), offs);
  const turb = turbidityStability(turbPts, tOn, o);
  const power = powerStability(toOnAxis(onlySteady(series.power, offs, o.powerSettleS), offs), tOn, o);
  // 최소 교반 시간은 [가루 넣음] 뒤부터(없으면 처음부터). 기준값 판정은 최소 30초.
  const fromS = finite(o.powderS) ? onTimeAt(o.powderS, offs) : 0;
  const ref = o.reference;
  const timeOpts = ref ? { ...o, minStirS: Math.max(o.minStirS, o.refMinStirFloorS ?? 30) } : o;
  const time = minStirProgress(Math.max(0, tOn - fromS), lastBefore(series.temp, t), timeOpts);
  if (ref && finite(ref.turb_v)) {
    // 기준값 판정과 같은 계산: 최근 3초 평균으로 도달률, 최근 refSteadyS 초 (최대−최소) ≤ 허용폭이면 안정
    const now3 = windowOf(turbPts, tOn, 3).map(([, v]) => v);
    const nowV = now3.length ? now3.reduce((a, b) => a + b, 0) / now3.length : null;
    const steadyWin = windowOf(turbPts, tOn, o.refSteadyS ?? 10).map(([, v]) => v);
    const spread = steadyWin.length >= 5 ? Math.max(...steadyWin) - Math.min(...steadyWin) : null;
    const rate = reachRate(nowV, ref.clear_v, ref.turb_v);
    const tol = o.refReachPct ?? 5;
    const reached = rate !== null ? Math.abs(rate - 100) <= tol
      : finite(nowV) ? (Math.abs(nowV - ref.turb_v) / ref.turb_v) * 100 <= tol : false;
    const stable = spread !== null && spread <= o.turbAllowV;
    return {
      value: rate === null ? null : Math.round(rate * 10) / 10,
      mode: 'reference', reach: { rate, reached, nowV }, stable: { spread, ok: stable },
      done: reached && stable && time.score >= 1, turb, power, time,
    };
  }
  // 기준값이 없을 때: 탁도 안정만(전력은 점수에서 뺌), 최소 교반 시간은 상한
  return {
    value: mixingIndex({ turb: turb.score, power: null, time: time.score }, o.weights ?? MI_DEFAULTS.weights),
    mode: 'stability', turb, power, time,
  };
}

/**
 * 시각 t 의 안정 지수와 구성요소. series = { turb, power, temp } 각 [t, v] 목록(시간순).
 * opts.offs = offIntervals(events): 모터가 꺼진 동안은 멈추기 직전 값을 그대로 둠(held).
 * value 는 최근 smoothS 초 평균(노이즈 하나에 튀지 않게), raw 는 그 순간 값.
 */
export function mixingIndexAt(series, t, opts = {}) {
  const o = { ...MI_DEFAULTS, ...opts };
  const offs = o.offs ?? [];
  const off = offs.find(([a, b]) => t > a && t <= b);
  const at = off ? off[0] : t;
  const base = rawAt(series, at, o, offs);
  const vals = [];
  for (let k = 0; k < Math.max(1, o.smoothS); k += 1) {
    const tk = at - k;
    if (tk <= 0) break;
    if (inOff(tk, offs)) continue;
    const v = k === 0 ? base.value : rawAt(series, tk, o, offs).value;
    if (finite(v)) vals.push(v);
  }
  const value = vals.length ? Math.round((vals.reduce((a, b) => a + b, 0) / vals.length) * 10) / 10 : base.value;
  return { ...base, value, raw: base.value, held: Boolean(off) };
}

/** 그래프용 안정 지수 추이 [[t, %]]. 최대 points 개로 균등 샘플. */
export function mixingIndexSeries(series, endS, opts = {}, points = 240) {
  if (!finite(endS) || endS <= 0) return [];
  const step = Math.max(1, endS / points);
  const out = [];
  for (let t = step; t <= endS + 1e-9; t += step) {
    const { value } = mixingIndexAt(series, t, opts);
    if (value !== null) out.push([t, value]);
  }
  return out;
}

/** 전력 [t, W] → 누적 Wh (사다리꼴, 표본 사이 maxGapS 초 이상 비면 그 구간은 maxGapS 로 자름). */
export function cumulativeWh(points, maxGapS = 5) {
  let wh = 0;
  for (let i = 1; i < (points?.length ?? 0); i += 1) {
    const [t0, v0] = points[i - 1]; const [t1, v1] = points[i];
    const dt = Math.min(Math.max(0, t1 - t0), maxGapS);
    if (finite(v0) && finite(v1)) wh += (Math.max(0, v0) + Math.max(0, v1)) / 2 * dt / 3600;
  }
  return wh;
}

/** 가루 100 g 당 사용 전력량(Wh). 가루 0 g(맑은 물)·미입력이면 null. */
export function energyPer100g(wh, soluteG) {
  if (!finite(wh) || !finite(soluteG) || soluteG <= 0) return null;
  return (wh * 100) / soluteG;
}

/**
 * 센서 칸 상태: 값이 없으면(null·미수신) '센서 대기', 값이 들어오면 자동으로 '수신 중'.
 * floorV 를 주면 |값| < floorV 도 대기로 봅니다(선이 빠진 ADAM 아날로그 입력은 0 V 근처로 읽힘).
 */
export function sensorBadge(value, floorV = 0) {
  if (!finite(value) || Math.abs(value) < floorV) return { waiting: true, text: '센서 대기' };
  return { waiting: false, text: '수신 중' };
}
