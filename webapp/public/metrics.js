/**
 * 파생 지표 (화면 표시용 · 순수 함수). 백엔드 퓨전 판정(webapp/mic/autoctl.py)과 같은 생각을 따릅니다.
 *
 *   혼합 지수 (Mixing Index, 0~100%)
 *     = 상부 탁도 안정도(최근 10초 최대−최소가 허용폭보다 얼마나 작은가)
 *     + 실시간 전력 변동 안정도(최근 10초 (최대−최소)/평균 이 15% 보다 얼마나 작은가)
 *     + 온도 보정 최소 교반 시간 달성률(25°C 아래 1°C 당 +1.5초, 최대 +30초)
 *     를 가중 합산(탁도 0.45 · 전력 0.30 · 시간 0.25 → 탁도:전력 = 0.6:0.4 유지).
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
  weights: Object.freeze({ turb: 0.45, power: 0.30, time: 0.25 }),
});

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
  let lo = Infinity; let hi = -Infinity; let sum = 0;
  for (const [, v] of win) { lo = Math.min(lo, v); hi = Math.max(hi, v); sum += v; }
  const mean = sum / win.length;
  const range = hi - lo;
  if (finite(o.saturationV) && mean <= o.saturationV) return { score: null, saturated: true, range, mean };
  return { score: clamp01(1 - range / Math.max(o.turbAllowV, 1e-6)), saturated: false, range, mean };
}

/** 전력 변동 안정도. 모터가 켜진 표본(powerFloorW 초과)만, powerMinSamples 미만이면 null. */
export function powerStability(points, t, opts = {}) {
  const o = { ...MI_DEFAULTS, ...opts };
  const win = windowOf(points, t, o.windowS).filter(([, v]) => v > o.powerFloorW);
  if (win.length < o.powerMinSamples) return { score: null, variation: null, avg: null };
  let lo = Infinity; let hi = -Infinity; let sum = 0;
  for (const [, v] of win) { lo = Math.min(lo, v); hi = Math.max(hi, v); sum += v; }
  const avg = sum / win.length;
  const variation = (hi - lo) / Math.max(avg, o.powerFloorW);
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

/** 세 안정도 → 0~100 %. 모두 없으면 null. */
export function mixingIndex({ turb = null, power = null, time = null } = {}, weights = MI_DEFAULTS.weights) {
  let wsum = 0; let acc = 0;
  for (const [key, value] of [['turb', turb], ['power', power], ['time', time]]) {
    if (!finite(value)) continue;
    wsum += weights[key];
    acc += weights[key] * clamp01(value);
  }
  return wsum > 0 ? Math.round((acc / wsum) * 1000) / 10 : null;
}

const lastBefore = (points, t) => {
  let found = null;
  for (const p of points ?? []) { if (p[0] <= t + 1e-9) found = p; else break; }
  return found ? found[1] : null;
};

/** 시각 t 의 혼합 지수와 구성요소. series = { turb, power, temp } 각 [t, v] 목록(시간순). */
export function mixingIndexAt(series, t, opts = {}) {
  const turb = turbidityStability(series.turb, t, opts);
  const power = powerStability(series.power, t, opts);
  const time = minStirProgress(t, lastBefore(series.temp, t), opts);
  return {
    value: mixingIndex({ turb: turb.score, power: power.score, time: time.score }, opts.weights ?? MI_DEFAULTS.weights),
    turb, power, time,
  };
}

/** 그래프용 혼합 지수 추이 [[t, %]]. 최대 points 개로 균등 샘플. */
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
