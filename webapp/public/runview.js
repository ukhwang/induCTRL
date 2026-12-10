/**
 * 실험 화면 옆 '실시간 센서' 칸 + 실험이 끝나면 자동으로 뜨는 '실험 결과' 칸.
 *
 *   MIC 로컬 서버(local_server.py)의 GET /api/live 를 1.5초마다 읽습니다.
 *   · 교반 중: 상부 탁도 · 전도도 · 온도 · 전력 숫자 + 작은 그래프가 계속 바뀜
 *   · 교반 끝: 그 배치의 시간 · 멈춘 이유 · 평균/마지막 값 · 그래프 · CSV 받기 를 자동으로 보여 줌
 * /api/live 가 없으면(인터넷 배포) 칸을 숨깁니다. 아래 시뮬레이터는 건드리지 않습니다.
 */
const root = document.querySelector('#run-view');
if (root) init(root);

const CHANNELS = [
  // 화면 표시만 3초 이동평균 + 소수 2자리 (ADC 0.003 V 떨림이 안 보이게). CSV 는 원래 값 그대로.
  { key: 'turbidity_top', label: '상부 탁도', unit: 'V', digits: 2, color: '#36745e', fallback: 'turbidity_bottom', smooth: 3, minSpan: 0.2 },
  { key: 'conductivity', label: '전도도', unit: 'V', digits: 2, color: '#2f5f8a', smooth: 3, minSpan: 0.2 },
  { key: 'temp_c', label: '온도', unit: '°C', digits: 1, color: '#b84b23' },
  { key: 'power_w', label: '모터 전력 (전압×전류)', unit: 'W', digits: 2, color: '#7a5a1f' },
];
const MATERIAL = { saltwater: '소금물', caco3: '탄산칼슘', caco3_top: '탄산칼슘(상부 탁도)' };
const DONE_TEXT = {
  AUTO_STOP_CONFIRMED: '다 섞여서 자동 정지',
  STOP_UNCONFIRMED: '정지 응답 없음 — 모터 확인',
  INTERRUPTED: '정지 버튼으로 멈춤',
  COMPLETED: '완료',
};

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

function sparkline(points, color, height = 46, minSpan = 1e-6) {
  if (points.length < 2) return `<svg class="rv-spark" viewBox="0 0 200 ${height}" aria-hidden="true"></svg>`;
  const t0 = points[0][0]; const t1 = points[points.length - 1][0] || t0 + 1;
  const st = stats(points); const span = Math.max(st.max - st.min, minSpan);
  const mid = (st.max + st.min) / 2; st.min = mid - span / 2;
  const step = Math.max(1, Math.floor(points.length / 300));
  const d = [];
  for (let i = 0; i < points.length; i += step) {
    const [t, v] = points[i];
    const x = ((t - t0) / Math.max(t1 - t0, 1e-6)) * 200;
    const y = height - 3 - ((v - st.min) / span) * (height - 6);
    d.push(`${d.length ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`);
  }
  return `<svg class="rv-spark" viewBox="0 0 200 ${height}" preserveAspectRatio="none" aria-hidden="true">`
    + `<path d="${d.join('')}" fill="none" stroke="${color}" stroke-width="1.8" vector-effect="non-scaling-stroke"/></svg>`;
}

function init(el) {
  const state = { lastId: null, lastStatus: null, shownResultFor: null, failures: 0 };

  async function tick() {
    let data;
    try {
      const res = await fetch('/api/live', { cache: 'no-store', signal: AbortSignal.timeout(5000) });
      if (!res.ok) throw new Error(String(res.status));
      data = await res.json();
      state.failures = 0;
    } catch {
      state.failures += 1;
      if (state.failures > 3) el.hidden = true;
      return schedule(5000);
    }
    if (data?.mode !== 'sqlite') { el.hidden = true; return schedule(15000); }
    el.hidden = false;
    render(data.live);
    schedule(document.hidden ? 10000 : 1500);
  }
  function schedule(ms) { setTimeout(tick, ms); }

  function render(run) {
    if (!run) {
      el.innerHTML = '<div class="rv-head"><span class="label">실시간 센서</span><span class="rv-badge">기록 없음</span></div>'
        + '<p class="rv-note">교반을 시작하면 여기에 센서 값이 바로 나옵니다.</p>';
      return;
    }
    const running = run.final_status === 'RUNNING';
    const series = Object.fromEntries(CHANNELS.map((c) => {
      let pts = seriesOf(run.samples, c.key);
      if (!pts.length && c.fallback) pts = seriesOf(run.samples, c.fallback);
      return [c.key, pts];
    }));
    const latestOf = (c) => run.latest?.[c.key]?.value ?? (c.fallback ? run.latest?.[c.fallback]?.value : null);

    const tiles = CHANNELS.map((c) => {
      const pts = smoothSeries(series[c.key], c.smooth);
      const value = pts.length ? pts[pts.length - 1][1] : latestOf(c);
      return `<div class="rv-tile" style="--c:${c.color}">
        <span class="label">${c.label}${c.smooth ? ` <small>(${c.smooth}초 평균)</small>` : ''}</span>
        <strong>${fmt(value, c.digits)}<span class="unit">${c.unit}</span></strong>
        ${sparkline(pts, c.color, 46, c.minSpan)}
      </div>`;
    }).join('');

    const phase = phaseOf(run.events);
    const badge = !running ? '정지'
      : phase === 'recheck' ? `멈추고 확인 중 · ${clock(run.elapsed_s)}`
        : phase === 'restir' ? `덜 섞임 → 다시 교반 · ${clock(run.elapsed_s)}`
          : `교반 중 · ${clock(run.elapsed_s)}`;
    const head = `<div class="rv-head"><span class="label">${running ? '실시간 센서' : '지난 실험 센서'}</span>
      <span class="rv-badge" data-run="${running ? (phase === 'recheck' ? 'check' : 'on') : 'off'}">${badge}</span></div>`;

    let result = '';
    if (!running) result = resultCard(run, series);
    el.innerHTML = head + `<div class="rv-tiles">${tiles}</div>` + result;

    // 방금 끝난 실험이면 결과 칸으로 스크롤해 '자동으로 빡' 보여 줍니다.
    const justFinished = state.lastId === run.id && state.lastStatus === 'RUNNING' && !running;
    state.lastId = run.id; state.lastStatus = run.final_status;
    if (justFinished && state.shownResultFor !== run.id) {
      state.shownResultFor = run.id;
      el.querySelector('.rv-result')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.querySelector('.rv-result')?.classList.add('rv-flash');
    }
  }

  function resultCard(run, series) {
    const stopEv = (run.events ?? []).find((e) => e.code === 'stop_requested');
    const cand = (run.events ?? []).find((e) => e.code === 'candidate');
    const reason = stopEv?.detail || DONE_TEXT[run.final_status] || run.final_status || '—';
    const rows = CHANNELS.map((c) => {
      const st = stats(series[c.key]);
      return `<tr><th>${c.label}</th><td>${st ? fmt(st.avg, c.digits) : '—'}</td><td>${st ? fmt(st.min, c.digits) : '—'} ~ ${st ? fmt(st.max, c.digits) : '—'}</td><td>${st ? fmt(st.last, c.digits) : '—'}</td><td>${c.unit}</td></tr>`;
    }).join('');
    const power = stats(series.power_w);
    const sm = run.summary ?? null;
    // 끝난 뒤 요약(run_summary)이 있으면 그 값, 없으면 화면 샘플로 대략 계산
    const onS = Number.isFinite(sm?.on_s) ? sm.on_s : (run.elapsed_s || 0);
    const wh = Number.isFinite(sm?.energy_wh) ? sm.energy_wh : (power ? (power.avg * onS) / 3600 : null);
    const joule = Number.isFinite(sm?.energy_j) ? sm.energy_j : (wh !== null ? wh * 3600 : null);
    const avgW = Number.isFinite(sm?.power_avg_w) ? sm.power_avg_w : (power ? power.avg : null);
    const maxW = Number.isFinite(sm?.power_max_w) ? sm.power_max_w : (power ? power.max : null);
    const est = sm && sm.energy_measured === false ? ' (정격 전력으로 추정)' : '';
    const energy = wh !== null ? `
        <div><dt>모터 켜진 시간</dt><dd>${clock(onS)}</dd></div>
        <div><dt>총 사용 전력량</dt><dd>${wh.toFixed(3)} Wh${est}</dd></div>
        <div><dt>전력 총합 (W×초)</dt><dd>${joule.toFixed(0)} J</dd></div>
        <div><dt>평균 / 최대 전력</dt><dd>${avgW !== null ? avgW.toFixed(2) : '—'} / ${maxW !== null ? maxW.toFixed(2) : '—'} W</dd></div>` : '';
    return `<div class="rv-result" role="status">
      <div class="rv-head"><span class="label">실험 결과 (자동 표시)</span>
        <a class="rv-csv" href="/api/csv?id=${encodeURIComponent(run.id)}">CSV 받기</a></div>
      <dl class="rv-facts">
        <div><dt>재료</dt><dd>${esc(MATERIAL[run.material] ?? run.material)}</dd></div>
        <div><dt>교반 시간</dt><dd>${clock(run.elapsed_s)}</dd></div>
        <div><dt>완료 판정</dt><dd>${cand && Number.isFinite(cand.elapsed_s) ? `${clock(cand.elapsed_s)} 에 다 섞임` : '판정 없음'}</dd></div>
        <div><dt>멈춘 이유</dt><dd>${esc(reason)}</dd></div>
        <div><dt>다시 교반</dt><dd>${(run.events ?? []).filter((e) => e.code === 'restir_started').length}회</dd></div>
        ${energy}
      </dl>
      <table class="rv-table"><thead><tr><th></th><th>평균</th><th>범위</th><th>마지막</th><th></th></tr></thead><tbody>${rows}</tbody></table>
      <p class="rv-note">전체 기록 비교는 <a href="/results">실험 기록</a> 화면에 있습니다.</p>
    </div>`;
  }

  tick();
}
