import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  MI_DEFAULTS, cumulativeWh, energyPer100g, minStirProgress, mixingIndex, mixingIndexAt, mixingIndexSeries,
  powerStability, sensorBadge, turbidityStability,
} from '../public/metrics.js';

const line = (from, to, fn) => {
  const out = [];
  for (let t = from; t <= to; t += 1) out.push([t, fn(t)]);
  return out;
};

test('turbidity stability: flat → 1, 0.05 V swing → 0, saturation band excluded', () => {
  assert.equal(turbidityStability(line(0, 20, () => 3.2), 20).score, 1);
  const swing = turbidityStability(line(0, 20, (t) => (t % 2 ? 3.2 : 3.25)), 20);
  assert.ok(Math.abs(swing.score) < 1e-9);
  const half = turbidityStability(line(0, 20, (t) => (t % 2 ? 3.2 : 3.225)), 20);
  assert.ok(Math.abs(half.score - 0.5) < 1e-9);
  const sat = turbidityStability(line(0, 20, () => 0.035), 20);
  assert.equal(sat.saturated, true);
  assert.equal(sat.score, null);
  assert.equal(turbidityStability([[0, 3], [1, 3]], 1).score, null);          // 표본 부족
});

test('power stability uses only motor-on samples and the 15 % band', () => {
  assert.equal(powerStability(line(0, 20, () => 7), 20).score, 1);
  const shaky = powerStability(line(0, 20, (t) => (t % 2 ? 6.0 : 7.9)), 20);
  assert.equal(shaky.score, 0);
  assert.ok(shaky.variation > 0.15);
  assert.equal(powerStability(line(0, 20, () => 0.1), 20).score, null);       // 모터 꺼짐(대기 전류)
  assert.equal(powerStability([], 20).score, null);
});

test('temperature-corrected minimum stir time', () => {
  assert.equal(minStirProgress(15, 25).effectiveS, 30);
  assert.equal(minStirProgress(15, 25).score, 0.5);
  assert.equal(minStirProgress(30, 15).effectiveS, 45);                       // 10°C × 1.5 s
  assert.equal(minStirProgress(0, -40).effectiveS, 60);                       // 최대 +30 s
  assert.equal(minStirProgress(40, null).effectiveS, 30);                     // 온도 없음 → 기본
  assert.equal(minStirProgress(90, 20).score, 1);
});

test('mixing index = 0.6 turb + 0.4 power, capped by min-stir progress', () => {
  assert.equal(mixingIndex({ turb: 1, power: 1, time: 1 }), 100);
  assert.equal(mixingIndex({ turb: 1, power: 0, time: 1 }), 60);
  assert.equal(mixingIndex({ turb: 1, power: null, time: 1 }), 100);          // 전력 없음 → 탁도만
  assert.equal(mixingIndex({ turb: 1, power: 1, time: 0.5 }), 50);           // 시간은 상한
  assert.equal(mixingIndex({ turb: 0.3, power: 0.3, time: 0.5 }), 30);        // 상한보다 낮으면 그대로
  assert.equal(mixingIndex({ time: 1 }), null);                               // 센서 없음
  const { weights } = MI_DEFAULTS;
  assert.equal(weights.turb, 0.6);
  assert.equal(weights.power, 0.4);
});

test('mixing index works without conductivity, power or temperature', () => {
  const series = { turb: line(0, 60, () => 3.1), power: [], temp: [] };
  const at = mixingIndexAt(series, 60);
  assert.equal(at.power.score, null);
  assert.equal(at.value, 100);
  const early = mixingIndexAt(series, 15);
  assert.ok(early.value < 100);
  const trend = mixingIndexSeries(series, 60, {}, 60);
  assert.ok(trend.length >= 50);                                             // 시작 직후 몇 초는 표본 부족
  assert.ok(trend.at(-1)[1] >= trend[10][1]);
  assert.equal(mixingIndexAt({ turb: [], power: [], temp: [] }, 0).value, null);  // 센서 없음
});

test('energy totals and efficiency per 100 g', () => {
  const wh = cumulativeWh(line(0, 3600, () => 7));
  assert.ok(Math.abs(wh - 7) < 1e-6);
  assert.ok(Math.abs(cumulativeWh([[0, 10], [100, 10]]) - (10 * 5) / 3600) < 1e-9);   // 빈 구간은 5초로 자름
  assert.equal(energyPer100g(0.2, 200), 0.1);
  assert.equal(energyPer100g(0.2, 0), null);
  assert.equal(energyPer100g(null, 100), null);
});

test('sensor badge shows waiting until a value arrives', () => {
  assert.deepEqual(sensorBadge(null), { waiting: true, text: '센서 대기' });
  assert.deepEqual(sensorBadge(undefined), { waiting: true, text: '센서 대기' });
  assert.equal(sensorBadge(0.42).waiting, false);
  assert.equal(sensorBadge(0.004, 0.05).waiting, true);                       // 선 빠진 AI_2 ≈ 0 V
  assert.equal(sensorBadge(1.3, 0.05).waiting, false);                        // 값이 들어오면 자동 활성화
});

test('one noise spike does not crash the score (trimmed range)', () => {
  const pts = line(0, 20, () => 3.2);
  pts[15] = [15, 3.5];                                   // 튀는 값 1개
  assert.equal(turbidityStability(pts, 20).score, 1);
});

test('pause: power 0 and spin-up spike do not move the index; value is held while off', async () => {
  const { offIntervals, onTimeAt } = await import('../public/metrics.js');
  const events = [{ code: 'paused', elapsed_s: 40 }, { code: 'resumed', elapsed_s: 60 }];
  const power = line(0, 90, (t) => (t > 40 && t <= 60 ? 0 : t === 61 || t === 62 ? 15 : 7));
  const turb = line(0, 90, () => 3.2);
  const series = { turb, power, temp: [] };
  const offs = offIntervals(events, 90);
  assert.deepEqual(offs, [[40, 60]]);
  assert.equal(onTimeAt(70, offs), 50);
  const before = mixingIndexAt(series, 40, { offs }).value;
  const during = mixingIndexAt(series, 50, { offs });
  assert.equal(during.held, true);
  assert.equal(during.value, before);
  for (let t = 61; t <= 90; t += 1) assert.ok(mixingIndexAt(series, t, { offs }).value >= 99, `t=${t}`);
});

test('gapIntervals: 데이터 끊김 구간(끊긴 시각 → 다시 들어온 시각, 열려 있으면 끝까지)', async () => {
  const { gapIntervals } = await import('../public/metrics.js');
  const events = [
    { code: 'sensor_stale_warn', elapsed_s: 20 }, { code: 'sensor_back', elapsed_s: 45 },
    { code: 'sensor_stale_warn', elapsed_s: 70 },
  ];
  assert.deepEqual(gapIntervals(events, 100), [[20, 45], [70, 100]]);
  assert.deepEqual(gapIntervals([], 100), []);
});
