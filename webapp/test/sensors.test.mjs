import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  NORMAL_MS, DELAYED_MS, SENSOR_CHANNELS, pickReading, relativeAge, sensorState,
} from '../public/sensors.js';

const T0 = Date.parse('2026-12-09T02:00:00.000Z');
const reading = (secondsAgo, extra = {}) => ({
  value: 47.6,
  status: 'OK',
  collected_at_utc: new Date(T0 - secondsAgo * 1000).toISOString(),
  ...extra,
});

test('the sensor tab shows the exhibit channels with their field paths', () => {
  assert.deepEqual(SENSOR_CHANNELS.map((channel) => channel.key),
    ['turbidity', 'conductivity', 'motor', 'temp_c', 'power_w']);
  assert.deepEqual(SENSOR_CHANNELS.map((channel) => channel.path),
    ['ADAM AI0', 'ADAM AI2', 'ADAM DO0', 'ADAM (ESP32)', 'Arduino USB']);
  assert.deepEqual(SENSOR_CHANNELS[2].keys, ['motor_on']);
  assert.deepEqual(SENSOR_CHANNELS[0].keys, ['turbidity_top', 'turbidity_bottom']);
});

test('four states follow the 2 s / 5 s receive windows', () => {
  assert.equal(sensorState({ reading: reading(0), now: T0 }).state, 'ok');
  assert.equal(sensorState({ reading: reading(1.9), now: T0 }).state, 'ok');
  assert.equal(sensorState({ reading: reading(2.1), now: T0 }).state, 'delayed');
  assert.equal(sensorState({ reading: reading(5), now: T0 }).state, 'delayed');
  assert.equal(sensorState({ reading: reading(12), now: T0 }).state, 'down');
  assert.equal(sensorState({ reading: null, now: T0 }).state, 'waiting');
  assert.equal(relativeAge(0), '방금 전');
  assert.equal(relativeAge(1200), '1초 전');
  assert.equal(relativeAge(12500), '12초 전');
  assert.equal(relativeAge(125000), '2분 전');
  assert.equal(NORMAL_MS, 2000);
  assert.equal(DELAYED_MS, 5000);
});

test('a receive error is a red broken line, a skipped cycle is yellow', () => {
  const broken = sensorState({ reading: reading(0, { status: 'READ_ERROR', value: null }), now: T0 });
  assert.equal(broken.state, 'down');
  assert.match(broken.memo, /읽기 오류/);
  const delayed = sensorState({ reading: reading(0, { status: 'SKIPPED_BUDGET', value: null }), now: T0 });
  assert.equal(delayed.state, 'delayed');
  const waiting = sensorState({ reading: reading(0, { status: 'UNMAPPED', value: null }), now: T0 });
  assert.equal(waiting.state, 'waiting');
});

test('a finished run keeps the last value but says why nothing arrives', () => {
  const state = sensorState({ reading: reading(90), now: T0, running: false });
  assert.equal(state.state, 'down');
  assert.match(state.memo, /교반 종료/);
});

test('the turbidity card reads top first and falls back to the old bottom field', () => {
  const channel = SENSOR_CHANNELS[0];
  assert.equal(channel.label, '상부 탁도');
  const both = pickReading(channel, { turbidity_top: reading(0), turbidity_bottom: reading(0, { value: 42.6 }) });
  assert.equal(both.field, 'turbidity_top');
  assert.equal(both.aliased, false);
  const legacy = pickReading(channel, { turbidity_bottom: reading(0, { value: 42.6 }) });
  assert.equal(legacy.field, 'turbidity_bottom');
  assert.equal(legacy.aliased, true);
  assert.equal(legacy.reading.value, 42.6);
  assert.equal(pickReading(channel, {}).reading, null);
});
