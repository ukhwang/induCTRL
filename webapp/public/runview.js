/**
 * LIVE 화면의 '핵심 KPI · 실시간 그래프 · 결과' (MIC 로컬 서버 전용).
 *
 *   GET /api/live     1.5초마다: 상부 탁도 · 전도도 · 온도 · 전력 표본 + 이벤트 + 끝난 배치 요약
 *   GET /api/results  20초마다(실험이 끝나면 바로): RUNNING · RULE · AI 비교 + 기준값
 *
 *   #kpi-bento   안정 지수(히어로) · 실시간 전력(W · 누적 Wh) · 상부 탁도(V) · 온도(°C) · 전도도(센서 대기)
 *   #run-view    안정 지수 추이 + 상부 탁도 그래프(chart.js) · 실험이 끝나면 결과 카드 자동 표시
 *   #run-compare 같은 투입량 기준 결과 비교(교반 시간 · Wh · 가루 100g당 Wh)
 *
 * /api/live 가 없으면(인터넷 배포) 모두 숨깁니다. 아래 시뮬레이터는 건드리지 않습니다.
 * 계산식은 metrics.js(순수 함수, 테스트 있음)에 있습니다.
 */
import { drawChart } from './chart.js';
import {
  MI_DEFAULTS, cumulativeWh, gapIntervals, offIntervals, energyPer100g, mixingIndexAt, mixingIndexSeries, sensorBadge,
} from './metrics.js';
import { tweenNumber } from './ui.js';

const MATERIAL = { saltwater: '소금물', caco3: '탄산칼슘', caco3_top: '탄산칼슘(상부 탁도)', caco3_bottom: '탄산칼슘(하부 탁도)' };
const MODE = { fixed: 'RUNNING', timed: '고정 시간', rule: 'RULE', ai: 'AI' };
const DONE_TEXT = {
  AUTO_STOP_CONFIRMED: '다 섞여서 자동 정지',
  STOP_UNCONFIRMED: '정지 응답 없음 — 모터 확인',
  INTERRUPTED: '정지 버튼으로 멈춤',
  COMPLETED: '완료',
};
const REASON = {
  mix_complete: '다 섞여서 자동 정지', fixed_time: '정해진 시간 끝', max_run_time: '최대 시간 안전 정지',
  shape_mixed: 'AI: 섞인 모양 → 멈추고 30초 확인',
  cycle_matched: '마지막 회차 탁도 유지 (품질 미확인)',
  cycle_unconfirmed: '정지 후 탁도 범위 이탈',
  cycle_limit: '회차 제한 도달 (목표 미확인)',
  cycle_interrupted: '회차 중단 (목표 미확인)',
  cycle_motor_error: '모터 제어 응답 오류',
  cycle_pause: '회차 정지',
  sensor_stale: '센서 끊김 안전 정지', manual_or_exit: '정지 버튼 (작업자)', no_material: '섞을 재료 없음(맑은 물)',
  restir_limit: '다시 교반 횟수 다 씀', reference_settled: '가라앉음 → 자동 STOP(기준)',
  reference_settle_timeout: '가라앉기 시간 초과 → STOP', clear_done: '맹물 30초 끝', settle_done: '대기 시간 끝',
};
const COLOR = { mi: '#2c5544', turb: '#36745e', power: '#7a5a1f', temp: '#b84b23', cond: '#2f5f8a' };
const TURB_SMOOTH_S = 3;
const COND_FLOOR_V = 0.05;   // 전도도 선이 빠진 AI_2 는 0 V 근처 → '센서 대기'

const esc = (text) => String(text ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = (value, digits) => (Number.isFinite(value) ? value.toFixed(digits) : '—');
const clock = (s) => {
  const v = Number.isFinite(s) ? Math.max(0, Math.round(s)) : 0;
  return `${String(Math.floor(v / 60)).padStart(2, '0')}:${String(v % 60).padStart(2, '0')}`;
};

/** 마지막 관련 이벤트로 지금 단계를 고릅니다: run(교반) · recheck(멈추고 확인) · restir(다시 교반). */
export function phaseOf(events) {
  let phase = 'run';
  for (const e of events ?? []) {
    if (e.code === 'recheck_started') phase = 'recheck';
    else if (e.code === 'restir_started') phase = 'restir';
    else if (e.code === 'recheck_ok') phase = 'done';
    else if (e.code === 'paused') phase = 'paused';
    else if (e.code === 'resumed') phase = 'run';
  }
  return phase;
}

/** samples([{elapsed_s, key: v}]) → 채널별 [t, v] 목록. */
export function seriesOf(samples, key) {
  const out = [];
  for (const s of samples ?? []) {
    const v = s[key];
    if (Number.isFinite(v) && Number.isFinite(s.elapsed_s)) out.push([s.elapsed_s, v]);
  }
  return out;
}

export function stats(points) {
  if (!points.length) return null;
  let min = Infinity; let max = -Infinity; let sum = 0;
  for (const [, v] of points) { min = Math.min(min, v); max = Math.max(max, v); sum += v; }
  return { min, max, avg: sum / points.length, last: points[points.length - 1][1], n: points.length };
}

// t초 창 이동평균: [t, v] 목록을 부드럽게
export function smoothSeries(points, windowS) {
  if (!windowS || points.length < 2) return points;
  const out = [];
  let lo = 0; let sum = 0;
  for (let i = 0; i < points.length; i += 1) {
    sum += points[i][1];
    while (points[i][0] - points[lo][0] > windowS) { sum -= points[lo][1]; lo += 1; }
    out.push([points[i][0], sum / (i - lo + 1)]);
  }
  return out;
}

/* ── '눌러서 보는' 계산 설명 (발표·전시용, 쉬운 말) ─────────────────────── */
const W = MI_DEFAULTS.weights;
const MI_EXPLAIN = `<details class="explain" id="mi-explain">
  <summary>도달률 · 안정 지수는 어떻게 계산하나요?</summary>
  <div class="explain-body">
    <p><b>기준값이 있는 양일 때 (RULE 정지 판정과 같은 식)</b></p>
    <p class="explain-formula">도달률 = (맹물 V − 지금 V) ÷ (맹물 V − 기준 V) × 100</p>
    <ul>
      <li><b>기준 V</b> = 같은 물·가루 양으로 '눈으로 봐도 다 섞일 때까지' 돌린 실험 3번 이상의 위쪽 탁도 평균(기준값 메뉴).</li>
      <li><b>맹물 V</b> = [맹물] 모드로 잰 맑은 물 값(자동 저장).</li>
      <li><b>정지</b> = 가루 넣은 뒤 최소 교반 시간(수온 보정, 최소 30초) 지남 + 도달률 95~105% + 최근 10초 탁도 흔들림 ≤ 허용폭 + 이 상태 5초 유지.</li>
      <li><b>멈춘 뒤</b> 30초 동안 탁도 변화가 기준 실험 때의 1.5배를 넘으면 다시 교반, 횟수를 다 쓰면 '실패'로 기록.</li>
    </ul>
    <p><b>기준값이 없을 때</b>: 안정 지수 = 최근 10초 탁도 흔들림이 허용폭보다 얼마나 작은가(0~100%). 최소 교반 시간의 절반이 지났으면 최대 50%.
      이것은 '잔잔함'이라 맹물이나 바닥에 가라앉은 상태도 높게 나올 수 있습니다. 그래서 기준값을 만들어 쓰는 것을 권장합니다.</p>
    <p><b>전력</b>은 점수와 정지 조건에서 뺐습니다. 작은 모터는 다 섞여도 전력이 거의 안 변할 수 있어서, 모터가 실제로 도는지 확인하고 절약량(Wh)을 재는 데만 씁니다.</p>
    <p><b>허용폭</b>은 맹물을 돌려서 잰 흔들림의 3배(실험 기록 → '맹물 기준으로'). 화면 숫자는 최근 8초 평균이고, PAUSE 중에는 멈추기 직전 값을 그대로 둡니다.
      <b>숫자(95~105%, 10초, 5초, 30초)는 시작값</b>이고 실험하면서 맞춥니다.</p>
  </div>
</details>`;

/** 에너지 효율 설명. 실험 값이 있으면 그 숫자로 계산 과정을 그대로 보여 줍니다. */
function energyExplain({ wh, onS, avgW, soluteG, estimated, ratedW } = {}) {
  const has = Number.isFinite(wh);
  const per = energyPer100g(wh, soluteG);
  const line1 = !has ? '' : estimated
    ? `<p class="explain-formula">${fmt(ratedW, 0)} W(정격) × ${fmt(onS, 1)}초 ÷ 3600 = ${fmt(wh, 3)} Wh <small>(전력 센서 값이 없어 추정)</small></p>`
    : `<p class="explain-formula">평균 ${fmt(avgW, 2)} W × ${fmt(onS, 1)}초 ÷ 3600 ≈ ${fmt(Number.isFinite(avgW) && Number.isFinite(onS) ? avgW * onS / 3600 : NaN, 3)} Wh
        <small>(실제 값 ${fmt(wh, 3)} Wh 는 1초마다 측정한 전력을 모두 더한 값)</small></p>`;
  const line2 = has && per !== null
    ? `<p class="explain-formula">${fmt(wh, 3)} Wh × 100 ÷ ${fmt(soluteG, 2)} g = ${per.toFixed(3)} Wh / 100 g</p>` : '';
  return `<details class="explain">
    <summary>에너지 효율은 어떻게 계산하나요?</summary>
    <div class="explain-body">
      <ul>
        <li><b>사용 전력량 (Wh)</b> = 1초마다 잰 모터 전력(W) × 시간(초)을 모두 더해 ÷ 3600<br>
          <span>모터 전력 = 24 V × (측정 전류 − 0.038 A 대기 전류). 일시정지·정지 중에는 더하지 않습니다.</span></li>
        <li><b>가루 100 g 당</b> = 사용 전력량 × 100 ÷ 넣은 가루(g)<br>
          <span>넣은 양이 달라도 같은 기준으로 비교하려고 100 g 당으로 맞춥니다. 가루 0 g(맑은 물)은 계산하지 않습니다.</span></li>
      </ul>
      ${line1}${line2}
      <p><span>예) 약 7 W 로 2분(120초) 돌리면 7 × 120 ÷ 3600 = 0.233 Wh, 가루 100 g 이면 0.233 Wh / 100 g.</span></p>
    </div>
  </details>`;
}

function sparkline(points, color, minSpan = 1e-6) {
  const height = 34;
  if (points.length < 2) return `<svg class="kpi-spark" viewBox="0 0 200 ${height}" aria-hidden="true"></svg>`;
  const t0 = points[0][0]; const t1 = points[points.length - 1][0] || t0 + 1;
  const st = stats(points); const span = Math.max(st.max - st.min, minSpan);
  const lo = (st.max + st.min) / 2 - span / 2;
  const step = Math.max(1, Math.floor(points.length / 200));
  const d = [];
  for (let i = 0; i < points.length; i += step) {
    const [t, v] = points[i];
    const x = ((t - t0) / Math.max(t1 - t0, 1e-6)) * 200;
    const y = height - 3 - ((v - lo) / span) * (height - 6);
    d.push(`${d.length ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`);
  }
  return `<svg class="kpi-spark" viewBox="0 0 200 ${height}" preserveAspectRatio="none" aria-hidden="true">`
    + `<path d="${d.join('')}" fill="none" stroke="${color}" stroke-width="1.6" vector-effect="non-scaling-stroke"/></svg>`;
}

const kpiRoot = document.querySelector('#kpi-bento');
const viewRoot = document.querySelector('#run-view');
const cmpRoot = document.querySelector('#run-compare');
if (viewRoot) init();

function init() {
  const state = { lastId: null, lastStatus: null, shownResultFor: null, failures: 0, settings: null, cmpAt: 0 };
  const kpi = buildKpis();
  viewRoot.innerHTML = `<div class="rv-head"><span class="label" id="rv-title">실시간 그래프</span><span class="rv-badge" id="rv-badge">기록 없음</span></div>
    <figure class="rv-chart-box">
      <figcaption><span class="legend-dot" style="--c:${COLOR.mi}"></span><span id="rv-mi-cap">안정 지수 추이 (%)</span></figcaption>
      <canvas id="rv-chart-mi" class="rv-chart" role="img" aria-label="안정 지수 추이 그래프"></canvas>
    </figure>
    ${MI_EXPLAIN}
    <figure class="rv-chart-box">
      <figcaption><span class="legend-dot" style="--c:${COLOR.turb}"></span>상부 탁도 (V, ${TURB_SMOOTH_S}초 평균)</figcaption>
      <canvas id="rv-chart-turb" class="rv-chart rv-chart-sm" role="img" aria-label="상부 탁도 그래프"></canvas>
    </figure>
    <div id="rv-result"></div>`;
  const chartMi = viewRoot.querySelector('#rv-chart-mi');
  const chartTurb = viewRoot.querySelector('#rv-chart-turb');
  const resultBox = viewRoot.querySelector('#rv-result');
  let lastDraw = null;

  function setHidden(hidden) {
    viewRoot.hidden = hidden;
    if (kpiRoot) kpiRoot.hidden = hidden;
    if (cmpRoot && hidden) cmpRoot.hidden = true;
  }

  async function tick() {
    let data;
    try {
      const res = await fetch('/api/live', { cache: 'no-store', signal: AbortSignal.timeout(5000) });
      if (!res.ok) throw new Error(String(res.status));
      data = await res.json();
      state.failures = 0;
    } catch (error) {
      console.warn('실시간 데이터 수신 오류', error);
      viewRoot.querySelector('#rv-badge').textContent = '수신 지연 · 재시도 중';
      state.failures += 1;
      if (state.failures > 3) setHidden(true);
      return schedule(5000);
    }
    if (data?.mode !== 'sqlite') { setHidden(true); return schedule(15000); }
    setHidden(false);
    try {
      render(data.live);
      if (Date.now() - state.cmpAt > 20000) loadCompare();
    } catch (error) {
      console.error('실시간 화면 표시 오류', error);
      viewRoot.querySelector('#rv-title').textContent = '화면 일부 표시 오류 · 재시도 중';
    } finally {
      schedule(document.hidden ? 10000 : 1500);
    }
  }
  function schedule(ms) { setTimeout(tick, ms); }

  function miOptions() {
    const s = state.settings ?? {};
    const opts = {};
    if (Number.isFinite(s.turbidity_max_range)) opts.turbAllowV = s.turbidity_max_range;
    if (Number.isFinite(s.min_stir_seconds)) opts.minStirS = s.min_stir_seconds;
    if (Number.isFinite(s.saturation_v)) opts.saturationV = s.saturation_v;
    if (Number.isFinite(s.power_stable_range)) opts.powerStableRange = s.power_stable_range;
    if (Number.isFinite(s.temp_min_stir_per_c)) opts.tempPerC = s.temp_min_stir_per_c;
    if (Number.isFinite(s.temp_min_stir_max_extra_s)) opts.tempMaxExtraS = s.temp_min_stir_max_extra_s;
    return opts;
  }

  function render(run) {
    if (!run) {
      paintPower(kpi, null);
      paintKpis(kpi, null);
      viewRoot.querySelector('#rv-title').textContent = '실시간 그래프';
      viewRoot.querySelector('#rv-badge').textContent = '기록 없음';
      resultBox.innerHTML = '<p class="rv-note">교반을 시작하면 안정 지수와 센서 값이 바로 나옵니다.</p>';
      lastDraw = null;
      drawCharts();
      return;
    }
    const running = run.final_status === 'RUNNING';
    let turbRaw = seriesOf(run.samples, 'turbidity_top');
    if (!turbRaw.length) turbRaw = seriesOf(run.samples, 'turbidity_bottom');
    const series = {
      turb: turbRaw,
      power: seriesOf(run.samples, 'power_w'),
      temp: seriesOf(run.samples, 'temp_c'),
      cond: seriesOf(run.samples, 'conductivity'),
    };
    const end = Number.isFinite(run.elapsed_s) ? run.elapsed_s : 0;
    const sm = run.summary ?? null;
    const liveWh = cumulativeWh(series.power);
    const wh = !running && Number.isFinite(sm?.energy_wh) ? sm.energy_wh : liveWh;
    const latest = (key, pts) => {
      if (pts.length) return pts[pts.length - 1][1];
      const v = run.latest?.[key]?.value;
      return Number.isFinite(v) ? v : null;
    };
    paintPower(kpi, {
      power: running ? latest('power_w', series.power) : (Number.isFinite(sm?.power_avg_w) ? sm.power_avg_w : latest('power_w', series.power)),
      powerIsAvg: !running && Number.isFinite(sm?.power_avg_w),
      wh,
    });
    const phase = phaseOf(run.events);
    viewRoot.querySelector('#rv-title').textContent = running ? '실시간 그래프' : '지난 실험 그래프';
    const badge = viewRoot.querySelector('#rv-badge');
    badge.textContent = !running ? '정지'
      : phase === 'paused' ? `일시정지 · ${clock(end)}`
      : phase === 'recheck' ? `멈추고 확인 중 · ${clock(end)}`
        : phase === 'restir' ? `덜 섞임 → 다시 교반 · ${clock(end)}`
          : `교반 중 · ${clock(end)}`;
    badge.dataset.run = running ? (phase === 'recheck' || phase === 'paused' ? 'check' : 'on') : 'off';

    const opts = { ...miOptions(), offs: offIntervals(run.events, end) };
    if (run.reference && Number.isFinite(run.reference.turb_v)) {       // 기준값 판정 실험: 도달률로 표시
      const clearV = Number.isFinite(run.powder?.clear_v) ? run.powder.clear_v : run.reference.clear_v;
      opts.reference = { turb_v: run.reference.turb_v, clear_v: Number.isFinite(clearV) ? clearV : null };
      if (Number.isFinite(run.reference.allow_v)) opts.turbAllowV = run.reference.allow_v;
      if (Number.isFinite(run.reference.steady_s)) opts.refSteadyS = run.reference.steady_s;
      if (Number.isFinite(run.reference.reach_pct)) opts.refReachPct = run.reference.reach_pct;
    }
    if (Number.isFinite(run.powder?.elapsed_s)) opts.powderS = run.powder.elapsed_s;
    state.miMode = opts.reference ? 'reference' : 'stability';
    const now = mixingIndexAt(series, end, opts);
    const turbSmooth = smoothSeries(series.turb, TURB_SMOOTH_S);
    paintKpis(kpi, {
      running,
      paused: running && phaseOf(run.events) === 'paused',
      powder: Boolean(run.powder),
      settle: (run.events ?? []).some((e) => e.code === 'settle_started'),
      mi: now,
      turb: turbSmooth.length ? turbSmooth[turbSmooth.length - 1][1] : latest('turbidity_top', []),
      temp: latest('temp_c', series.temp),
      cond: latest('conductivity', series.cond),
      mlProb: sm?.control_mode === 'ai' || run.payload?.control_mode === 'ai' || Number.isFinite(run.latest?.ml_prob?.value)
        ? (Number.isFinite(run.latest?.ml_prob?.value) ? run.latest.ml_prob.value : null) : null,
      sparks: { power: series.power, turb: turbSmooth, temp: series.temp, cond: series.cond },
    });

    lastDraw = {
      end: Math.max(end, 10),
      mi: mixingIndexSeries(series, end, opts).map(([t, v]) => ({ elapsed_s: t, mixing_index: Math.max(0, Math.min(120, v)) })),
      miMode: state.miMode,
      turb: turbSmooth.map(([t, v]) => ({ elapsed_s: t, turbidity: v })),
      gaps: gapIntervals(run.events, end),
    };
    drawCharts();

    if (running) {
      if (resultBox.innerHTML) { resultBox.innerHTML = ''; delete resultBox.dataset.for; }
    } else if (resultBox.dataset.for !== `${run.id}:${sm ? 1 : 0}`) {
      // 실험 끝 시점(RUNNING 은 마지막 PAUSE)의 안정 지수
      const atEnd = Number.isFinite(sm?.ended_at_s) ? mixingIndexAt(series, sm.ended_at_s, opts) : now;
      resultBox.innerHTML = resultCard(run, series, wh, atEnd);
      resultBox.dataset.for = `${run.id}:${sm ? 1 : 0}`;
    }

    // 방금 끝난 실험이면 결과 칸을 보여 주고 비교표를 새로 읽습니다.
    const justFinished = state.lastId === run.id && state.lastStatus === 'RUNNING' && !running;
    state.lastId = run.id; state.lastStatus = run.final_status;
    if (justFinished && state.shownResultFor !== run.id) {
      state.shownResultFor = run.id;
      resultBox.querySelector('.rv-result')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      resultBox.querySelector('.rv-result')?.classList.add('rv-flash');
      setTimeout(loadCompare, 1500);
    }
  }

  function drawCharts() {
    const d = lastDraw;
    const end = d?.end ?? 60;
    const refMode = d?.miMode === 'reference';
    const cap = viewRoot.querySelector('#rv-mi-cap');
    if (cap) cap.textContent = refMode ? '도달률 추이 (%, 기준값 = 100)' : '안정 지수 추이 (%)';
    drawChart(chartMi, [{ samples: d?.mi ?? [], color: COLOR.mi }], {
      key: 'mixing_index', unit: '%', min: 0, max: end, formatTime: clock, yMin: 0, yMax: refMode ? 120 : 100, gaps: d?.gaps,
      fill: ['#d5e4da', '#f4f8f5'], emptyText: refMode ? '교반을 시작하면 도달률이 그려집니다' : '교반을 시작하면 안정 지수가 그려집니다',
    });
    drawChart(chartTurb, [{ samples: d?.turb ?? [], color: COLOR.turb }], {
      key: 'turbidity', unit: 'V', min: 0, max: end, formatTime: clock, gaps: d?.gaps,
      fill: ['#dcebe2', '#f7faf8'], emptyText: '상부 탁도 값 대기',
    });
  }
  window.addEventListener('resize', () => requestAnimationFrame(drawCharts), { passive: true });

  /** 합격/불합격: 멈춘 순간 도달률 95~105 % + 멈춘 뒤 30초 변화가 기준 이하 (RUNNING 은 작업자 판단). */
  function verdict(sm, run) {
    if (!sm || sm.control_mode === 'fixed' || !sm.quality) return '';
    const ok = sm.quality === 'ok';
    const sh = sm.ai?.policy === 'shape_ai' ? sm.ai : null;
    const lim = sh?.limits?.drift;
    if (Number.isFinite(sh?.early_limit)) {
      const percent = (value) => Number.isFinite(value) ? (value * 100).toFixed(1) + '%' : '측정 부족';
      const basis = sh.recipe_limit ? '배합별' : '공통';
      return `<div class="rv-em"><dt>10초 초기 안정성</dt><dd>
        <strong>${ok ? '합격 ✓' : '불합격 ✗'}</strong> · 변화 ${percent(sh.drift_10s)}
        (${basis} 허용 ${percent(sh.early_limit)}, 0.03 V 미만은 잡음으로 처리)
        <br>30초 변화 ${percent(sh.drift_30s)} (별도 기록)</dd></div>`;
    }
    // 이전 실험은 저장 당시 30초 기준으로 표시한다.
    const why = sh
      ? (Number.isFinite(sh.drift)
        ? ` · 멈춘 뒤 30초 변화 ${(sh.drift * 100).toFixed(1)}% (허용 ${Number.isFinite(lim) ? (lim * 100).toFixed(1) : '—'}%)`
        : ' · 멈춘 뒤 확인 값 없음')
      : Number.isFinite(sm.stop_reach) ? ` · 멈춘 순간 도달률 ${sm.stop_reach.toFixed(0)}%` : '';
    return `<div class="rv-em"><dt>판정</dt><dd><strong style="color:${ok ? '#2c5544' : '#b3261e'}">${ok ? '합격 ✓' : '불합격 ✗'}</strong>${esc(why)}</dd></div>`;
  }

  function resultCard(run, series, wh, mi) {
    const stopEv = (run.events ?? []).find((e) => e.code === 'stop_requested');
    const cand = (run.events ?? []).find((e) => e.code === 'candidate');
    const sm = run.summary ?? null;
    const reason = REASON[sm?.stop_reason] || stopEv?.detail || DONE_TEXT[run.final_status] || run.final_status || '—';
    const onS = Number.isFinite(sm?.on_s) ? sm.on_s : (run.elapsed_s || 0);
    const est = sm && sm.energy_measured === false ? ' (추정)' : '';
    const per100 = energyPer100g(wh, Number(sm?.solute_g));
    const fusion = sm?.fusion ?? {};
    const amount = sm && (sm.water_l != null || sm.solute_g != null)
      ? `물 ${sm.water_l ?? '—'} L · 가루 ${sm.solute_g ?? '—'} g` : '—';
    return `<div class="rv-result" role="status">
      <div class="rv-head"><span class="label">실험 결과</span>
        <a class="rv-csv" href="/api/csv?id=${encodeURIComponent(run.id)}">CSV 받기</a></div>
      <dl class="rv-facts">
        ${verdict(sm, run)}
        <div><dt>재료 · 양</dt><dd>${esc(MATERIAL[run.material] ?? run.material)} · ${esc(amount)}</dd></div>
        <div><dt>모드</dt><dd>${esc(MODE[sm?.control_mode] ?? '—')}</dd></div>
        <div><dt>모터 켜진 시간</dt><dd>${clock(onS)}</dd></div>
        ${sm?.ai?.policy === 'cycle_ai'
          ? `<div><dt>회차 제어</dt><dd>${sm.ai.matched ? '마지막 탁도 범위 유지' : '목표 미확인'}</dd></div>`
          : sm?.ai?.policy === 'shape_ai'
            ? `<div><dt>AI 섞임 판정</dt><dd>${Number.isFinite(sm.decided_at_s) ? clock(sm.decided_at_s) : '판정 없음'}</dd></div>`
            : `<div><dt>다 섞임 판정</dt><dd>${cand && Number.isFinite(cand.elapsed_s) ? clock(cand.elapsed_s) : '판정 없음'}</dd></div>`}
        <div><dt>멈춘 이유</dt><dd>${esc(reason)}</dd></div>
        <div><dt>안정 지수 (끝)</dt><dd>${mi?.value != null ? `${fmt(mi.value, 0)} %` : '—'}</dd></div>
        <div><dt>총 사용 전력량</dt><dd>${fmt(wh, 3)} Wh${est}</dd></div>
        <div class="rv-em"><dt>에너지 효율</dt><dd>${per100 !== null ? `${per100.toFixed(3)} Wh / 100 g` : '— (가루 0 g)'}</dd></div>
        ${Number.isFinite(fusion.effective_min_stir_s) ? `<div><dt>최소 교반 (온도 보정)</dt><dd>${fmt(fusion.effective_min_stir_s, 1)} 초${Number.isFinite(fusion.temp_c) ? ` · ${fmt(fusion.temp_c, 1)} °C` : ''}</dd></div>` : ''}
        <div><dt>다시 교반</dt><dd>${(run.events ?? []).filter((e) => e.code === 'restir_started').length}회</dd></div>
        ${sm?.pauses ? `<div><dt>일시정지 · 다시 시작</dt><dd>${sm.pauses}회 · ${sm.resumes ?? 0}회 (멈춘 ${fmt(sm.pause_total_s, 0)}초 제외)</dd></div>` : ''}
      </dl>
      ${energyExplain({ wh, onS, avgW: sm?.power_avg_w, soluteG: Number(sm?.solute_g),
    estimated: sm?.energy_measured === false, ratedW: sm?.motor_rated_w })}
    </div>`;
  }

  /* ── 결과 비교 (같은 투입량 기준) ─────────────────────────────────── */
  async function loadCompare() {
    state.cmpAt = Date.now();
    try {
      const res = await fetch('/api/results', { cache: 'no-store', signal: AbortSignal.timeout(6000) });
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      state.settings = data.settings ?? null;
      renderCompare(data.compare ?? []);
    } catch {
      if (cmpRoot) cmpRoot.hidden = true;
    }
  }

  let cmpBody = null;
  function renderCompare(items) {
    if (!cmpRoot) return;
    if (!cmpBody) {
      cmpRoot.innerHTML = `<div class="cmp-body"></div>${energyExplain()}`;
      cmpBody = cmpRoot.querySelector('.cmp-body');
    }
    const item = items.find((c) => c.material === 'caco3_top') ?? items.find((c) => c.material === 'caco3') ?? items[0];
    cmpRoot.hidden = false;
    if (!item) {
      cmpBody.innerHTML = `<div class="rv-head"><span class="label">결과 비교</span><a class="rv-csv" href="/results">실험 기록</a></div>
        <p class="rv-note">RUNNING(작업자 판단) 한 번과 RULE 또는 AI 한 번을 같은 양으로 돌리면 여기서 비교됩니다.</p>`;
      return;
    }
    const modes = ['fixed', 'rule', 'ai'];
    const cell = (m, fn) => `<td>${item[m] ? fn(item[m]) : '—'}</td>`;
    const per100 = (r) => {
      const v = Number.isFinite(r.wh_per_100g) ? r.wh_per_100g : energyPer100g(r.energy_wh, r.solute_g);
      return v === null ? '—' : `${v.toFixed(3)}`;
    };
    const stopsText = (r) => {
      const again = r.control_mode === 'fixed' ? r.resumes : r.restirs;
      if (r.stops == null && again == null) return '—';
      return `${r.stops ?? '—'}회 · ${again ?? '—'}회`;
    };
    const vs = (m) => {
      if (m === 'fixed') return item.fixed ? '기준' : '—';
      const v = item.vs?.[m];
      if (!v) return '—';
      if (v.quality_unknown) return '회차 제어 · 품질 미확인';
      if (v.quality_fail) return '<span class="rv-warn">품질 미달</span>';
      const word = (x) => (x === null || x === undefined ? '—' : `${Math.abs(x).toFixed(1)}% ${x >= 0 ? '↓' : '↑'}`);
      return `시간 ${word(v.time_saved_pct)} · 전력 ${word(v.energy_saved_pct)}`;
    };
    const a = item.amount ?? {};
    const amountText = a.water_l != null || a.solute_g != null ? `물 ${a.water_l ?? '—'} L · 가루 ${a.solute_g ?? '—'} g 기준` : '투입량 미입력';
    const warn = item.amount_mismatch ? '<p class="rv-warn">넣은 양이 다른 실험이 섞여 있어요 (참고용 비교)</p>' : '';
    const fair = item.fair;
    const fairBest = fair ? ['rule', 'ai'].find((m) => Number.isFinite(fair.saved_pct?.[m])) : null;
    const fairTable = fair ? `<p class="rv-note">공평 비교 · 물 ${fair.water_l ?? '—'} L · 가루 ${fair.solute_g ?? '—'} g · 기준값 실험 제외 · 실패·다시 교반 전력 포함</p>
      <table class="cmp-table"><thead><tr><th></th>${['timed', 'rule', 'ai'].map((m) => `<th>${MODE[m]}</th>`).join('')}</tr></thead><tbody>
        <tr><th>실험 · 합격</th>${['timed', 'rule', 'ai'].map((m) => { const v = fair.modes[m]; return `<td>${v.runs ? `${v.runs}회 중 ${v.passes}회` : '—'}</td>`; }).join('')}</tr>
        <tr class="cmp-em"><th>합격 1회당 (Wh)</th>${['timed', 'rule', 'ai'].map((m) => { const v = fair.modes[m]; return `<td>${v.wh_per_pass != null ? fmt(v.wh_per_pass, 3) : (v.runs ? '합격 0회' : '—')}</td>`; }).join('')}</tr>
        <tr><th>고정 시간 대비</th>${['timed', 'rule', 'ai'].map((m) => { if (m === 'timed') return `<td>${fair.modes.timed.runs ? '기준' : '—'}</td>`; const x = fair.saved_pct?.[m]; return `<td>${Number.isFinite(x) ? `${Math.abs(x).toFixed(1)}% ${x >= 0 ? '↓' : '↑'}` : '—'}</td>`; }).join('')}</tr>
      </tbody></table>` : '';
    const headline = fairBest
      ? `<p class="cmp-headline"><strong>${Math.abs(fair.saved_pct[fairBest]).toFixed(1)}%</strong> ${fair.saved_pct[fairBest] >= 0 ? '전력 절약' : '전력 더 씀'} <span>고정 시간 대비 · 합격 1회당 · ${MODE[fairBest]}</span></p>`
      : Number.isFinite(item.energy_saved_pct)
      ? `<p class="cmp-headline"><strong>${Math.abs(item.energy_saved_pct).toFixed(1)}%</strong> ${item.energy_saved_pct >= 0 ? '전력 절약' : '전력 더 씀'} <span>RUNNING 대비 · ${item.vs?.rule ? 'RULE' : 'AI'}</span></p>` : '';
    cmpBody.innerHTML = `<div class="rv-head"><span class="label">결과 비교 · ${esc(MATERIAL[item.material] ?? item.material)}</span>
        <a class="rv-csv" href="/results">실험 기록 →</a></div>
      ${headline}${fairTable}<p class="rv-note">${esc(amountText)} · 모드마다 최근 1회</p>${warn}
      <table class="cmp-table"><thead><tr><th></th>${modes.map((m) => `<th>${MODE[m]}</th>`).join('')}</tr></thead><tbody>
        <tr><th>교반 시간</th>${modes.map((m) => cell(m, (r) => clock(r.on_s))).join('')}</tr>
        <tr><th>사용 전력량 (Wh)</th>${modes.map((m) => cell(m, (r) => fmt(r.energy_wh, 3))).join('')}</tr>
        <tr class="cmp-em"><th>가루 100g당 (Wh)</th>${modes.map((m) => cell(m, per100)).join('')}</tr>
        <tr><th>멈춤 · 다시 교반</th>${modes.map((m) => cell(m, stopsText)).join('')}</tr>
        <tr><th>합격 (같은 양)</th>${modes.map((m) => { const p = item.pass?.[m]; return `<td>${p?.total ? `${p.total}회 중 ${p.ok}회` : '—'}</td>`; }).join('')}</tr>
        <tr><th>RUNNING 대비</th>${modes.map((m) => `<td>${vs(m)}</td>`).join('')}</tr>
      </tbody></table>`;
  }

  loadCompare();
  tick();
}

/* ── KPI 카드: 한 번 만들고 숫자만 바꿉니다(데모 영상에서 깜빡임 없음) ───────── */
function buildKpis() {
  if (!kpiRoot) return null;
  kpiRoot.innerHTML = `
    <article class="kpi kpi-hero">
      <div class="kpi-top"><span class="kpi-label" data-k="mi-label">안정 지수 <small>Stability Index</small></span><span class="kpi-chip" data-k="state">대기</span></div>
      <button type="button" class="kpi-info" data-k="info" aria-controls="mi-explain">ⓘ 계산 방법</button>
      <strong class="kpi-value"><span data-k="mi">—</span><span class="kpi-unit">%</span></strong>
      <span class="kpi-meter" aria-hidden="true"><i data-k="meter"></i></span>
      <ul class="kpi-parts">
        <li>탁도 안정 <b data-k="p-turb">—</b></li>
        <li data-k="power-li">전력 (참고) <b data-k="p-power">—</b></li>
        <li>최소 시간 <b data-k="p-time">—</b></li>
        <li data-k="ai-li" hidden>AI 합격 확률 <b data-k="p-ai">—</b></li>
      </ul>
    </article>
    <article class="kpi" style="--c:${COLOR.power}">
      <span class="kpi-label" data-k="power-label">실시간 전력</span>
      <strong class="kpi-value"><span data-k="power">—</span><span class="kpi-unit">W</span></strong>
      <span class="kpi-sub">누적 <b data-k="wh">—</b> Wh</span>
      <span data-k="spark-power"></span>
    </article>
    <article class="kpi" style="--c:${COLOR.turb}">
      <span class="kpi-label">상부 탁도 <small>${TURB_SMOOTH_S}초 평균</small></span>
      <strong class="kpi-value"><span data-k="turb">—</span><span class="kpi-unit">V</span></strong>
      <span class="kpi-sub" data-k="turb-sub">10초 흔들림 —</span>
      <span data-k="spark-turb"></span>
    </article>
    <article class="kpi" style="--c:${COLOR.temp}">
      <span class="kpi-label">온도</span>
      <strong class="kpi-value"><span data-k="temp">—</span><span class="kpi-unit">°C</span></strong>
      <span class="kpi-sub" data-k="temp-sub">최소 교반 —</span>
      <span data-k="spark-temp"></span>
    </article>
    <article class="kpi kpi-cond" data-waiting="true" style="--c:${COLOR.cond}">
      <div class="kpi-top"><span class="kpi-label">전도도</span><span class="kpi-badge" data-k="cond-badge">센서 대기</span></div>
      <strong class="kpi-value"><span data-k="cond">—</span><span class="kpi-unit">V</span></strong>
      <span data-k="spark-cond"></span>
    </article>`;
  const q = (k) => kpiRoot.querySelector(`[data-k="${k}"]`);
  q('info')?.addEventListener('click', () => {
    const box = document.querySelector('#mi-explain');
    if (!box) return;
    box.open = true;
    box.scrollIntoView({ behavior: 'smooth', block: 'center' });
  });
  return {
    mi: q('mi'), miLabel: q('mi-label'), meter: q('meter'), state: q('state'), pTurb: q('p-turb'), pPower: q('p-power'), pTime: q('p-time'),
    aiLi: q('ai-li'), pAi: q('p-ai'),
    power: q('power'), powerLabel: q('power-label'), wh: q('wh'), turb: q('turb'), turbSub: q('turb-sub'),
    temp: q('temp'), tempSub: q('temp-sub'), cond: q('cond'), condBadge: q('cond-badge'),
    condCard: kpiRoot.querySelector('.kpi-cond'),
    spark: { power: q('spark-power'), turb: q('spark-turb'), temp: q('spark-temp'), cond: q('spark-cond') },
  };
}

/** 숫자는 부드럽게, 값이 없으면 연한 '--' (센서 미수신이 화면에서 바로 보이게). */
function showNumber(node, value, digits) {
  if (Number.isFinite(value)) {
    node.removeAttribute('data-empty');
    tweenNumber(node, value, { digits });
  } else {
    tweenNumber(node, NaN);
    node.textContent = '--';
    node.setAttribute('data-empty', '');
  }
}

const pct = (score) => (Number.isFinite(score) ? `${Math.round(score * 100)}%` : '—');

function paintPower(k, v) {
  if (!k) return;
  k.powerLabel.textContent = v && !v.running && v.powerIsAvg ? '평균 전력' : '실시간 전력';
  showNumber(k.power, v?.power, 2);
  k.wh.textContent = fmt(v?.wh, 3);
}

function paintKpis(k, v) {
  if (!k) return;
  const mi = v?.mi?.value;
  const refMode = v?.mi?.mode === 'reference';
  const label = refMode ? '도달률 <small>기준값 = 100%</small>' : '안정 지수 <small>Stability Index</small>';
  if (k.miLabel.innerHTML !== label) k.miLabel.innerHTML = label;
  showNumber(k.mi, mi, 0);
  k.meter.style.transform = `scaleX(${Number.isFinite(mi) ? Math.min(1, Math.max(0, mi / 100)) : 0})`;
  k.state.textContent = !v ? '대기' : v.settle ? (v.running ? '가라앉는 중' : '가라앉히기 끝') : v.paused ? '일시정지' : !v.running ? '정지'
    : refMode ? (v.mi?.done ? '정지 조건 충족' : '교반 중')
      : (mi >= 90 ? '잔잔함' : '교반 중');
  k.state.dataset.on = v?.running ? 'true' : 'false';
  k.pTurb.textContent = refMode ? (v.mi.stable?.spread == null ? '—' : `${v.mi.stable.ok ? '✓' : '✗'} ${v.mi.stable.spread.toFixed(3)} V`)
    : v?.mi?.turb?.saturated ? '포화' : pct(v?.mi?.turb?.score);
  k.pPower.textContent = pct(v?.mi?.power?.score);
  k.pTime.textContent = pct(v?.mi?.time?.score);
  const ai = Number.isFinite(v?.mlProb) ? v.mlProb : null;
  k.aiLi.hidden = ai === null;
  k.pAi.textContent = pct(ai);

  showNumber(k.turb, v?.turb, 2);
  const t = v?.mi?.turb;
  k.turbSub.textContent = t?.saturated ? '포화 — 전력으로 판단'
    : Number.isFinite(t?.range) ? `10초 흔들림 ${t.range.toFixed(3)} V` : '10초 흔들림 —';
  showNumber(k.temp, v?.temp, 1);
  const eff = v?.mi?.time?.effectiveS;
  k.tempSub.textContent = Number.isFinite(eff) ? `최소 교반 ${eff.toFixed(1)}초` : `최소 교반 ${MI_DEFAULTS.minStirS}초`;

  const badge = sensorBadge(v?.cond, COND_FLOOR_V);
  k.condCard.dataset.waiting = String(badge.waiting);
  k.condBadge.textContent = badge.text;
  showNumber(k.cond, badge.waiting ? null : v.cond, 2);

  const spark = (node, pts, color, minSpan) => { node.innerHTML = sparkline(pts ?? [], color, minSpan); };
  spark(k.spark.power, v?.sparks?.power, COLOR.power, 0.5);
  spark(k.spark.turb, v?.sparks?.turb, COLOR.turb, 0.2);
  spark(k.spark.temp, v?.sparks?.temp, COLOR.temp, 1);
  spark(k.spark.cond, v?.sparks?.cond, COLOR.cond, 0.2);
}
