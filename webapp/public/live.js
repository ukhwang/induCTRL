/**
 * 전시장 실제 교반기 제어 패널.
 *
 *   폰 → POST /api/command → Neon stir_commands → MIC(mic/agent.py) → 실제 모터
 *   폰 ← GET  /api/command/status  (명령 상태 · MIC 온라인 · 최근 명령)
 *
 * DB 가 없는 배포(/api/command 가 없거나 sim_only)에서는 패널을 숨기고
 * 위쪽 시뮬레이터만 그대로 동작합니다. 센서 값은 app.js 의 /api/snapshot 이 담당합니다.
 */
import { mountSegments, paintSegments } from './ui.js';

const panel = document.querySelector('#live-panel');
if (panel) init(panel);

const POLL_ACTIVE_MS = 1500;
const POLL_IDLE_MS = 2500;
const POLL_HIDDEN_MS = 15000;

const STATUS_TEXT = {
  PENDING: 'MIC 로 전달 중',
  RUNNING: '실행 중',
  COMPLETED: '완료',
  FAILED: '실패',
  CANCELED: '취소',
};
const ACTION_TEXT = { START: '시작', STOP: '정지', PAUSE: '일시정지', RESUME: '다시 시작' };

function init(root) {
  const el = {
    device: root.querySelector('#live-device'),
    deviceText: root.querySelector('#live-device-text'),
    form: root.querySelector('#live-form'),
    water: root.querySelector('#live-water'),
    solute: root.querySelector('#live-solute'),
    waterOut: root.querySelector('#live-water-out'),
    soluteOut: root.querySelector('#live-solute-out'),
    rpm: root.querySelector('#live-rpm'),
    rpmOut: root.querySelector('#live-rpm-out'),
    mode: root.querySelector('#live-mode'),
    pinField: root.querySelector('#live-pin-field'),
    pin: root.querySelector('#live-pin'),
    start: root.querySelector('#live-start'),
    stop: root.querySelector('#live-stop'),
    pause: root.querySelector('#live-pause'),
    powder: root.querySelector('#live-powder'),
    ref: root.querySelector('#live-ref'),
    fold: root.querySelector('#live-fold'),
    foldNote: root.querySelector('#live-fold-note'),
    title: root.querySelector('.live-title'),
    note: root.querySelector('#live-note'),
    state: root.querySelector('#live-state'),
    stateText: root.querySelector('#live-state-text'),
    stateDetail: root.querySelector('#live-state-detail'),
    facts: root.querySelector('#live-facts'),
    history: root.querySelector('#live-history'),
  };

  const state = {
    visible: false,
    mode: null,
    status: null,
    busy: false,
    timer: null,
    pinRequired: false,
    noteKind: '',
    expanded: false,
    runStartedAt: null,
    detailText: '',
  };
  let elapsedTimer = null;
  const liveTitle = el.title?.textContent ?? '';

  const fmtTime = (value) => (value ? new Date(value).toLocaleTimeString('ko-KR', { hour12: false }) : '—');
  const fmtAge = (seconds) => {
    if (!Number.isFinite(seconds)) return '—';
    if (seconds < 1) return '방금';
    if (seconds < 60) return `${Math.round(seconds)}초 전`;
    if (seconds < 3600) return `${Math.round(seconds / 60)}분 전`;
    if (seconds < 86400) return `${Math.round(seconds / 3600)}시간 전`;
    return `${Math.round(seconds / 86400)}일 전`;
  };
  const clock = (seconds) => {
    const value = Number.isFinite(seconds) ? Math.max(0, Math.floor(seconds)) : 0;
    return `${String(Math.floor(value / 60)).padStart(2, '0')}:${String(value % 60).padStart(2, '0')}`;
  };

  /** 운전 중에는 서버를 더 부르지 않고 경과시간만 1초마다 다시 씁니다. */
  function tickElapsed() {
    if (elapsedTimer) return;
    elapsedTimer = setInterval(() => {
      if (!state.runStartedAt) {
        clearInterval(elapsedTimer);
        elapsedTimer = null;
        return;
      }
      if (document.hidden) return;
      const seconds = (Date.now() - state.runStartedAt) / 1000;
      el.stateDetail.textContent = `${state.detailText} · 경과 ${clock(seconds)}`;
    }, 1000);
  }

  const escape = (value) => String(value).replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[char]));

  /* ── 입력 ──────────────────────────────────────────────────────────── */
  const readForm = () => ({
    material: el.form.querySelector('input[name="lmaterial"]:checked')?.value ?? 'caco3',
    water_l: Number(el.water.value),
    solute_g: Number(el.solute.value),
    control_mode: [...el.mode.querySelectorAll('button')]
      .find((button) => button.getAttribute('aria-pressed') === 'true')?.dataset.mode ?? 'rule',
    target_rpm_pct: Number(el.rpm.value),
    ...(document.getElementById('live-label')?.value.trim()
      ? { label: document.getElementById('live-label').value.trim().slice(0, 40) } : {}),
  });

  const syncOutputs = () => {
    if (el.waterOut) el.waterOut.textContent = `${el.water.value} L`;
    if (el.soluteOut) el.soluteOut.textContent = `${el.solute.value} g`;
    el.rpmOut.textContent = `${el.rpm.value}%`;
  };

  const setNote = (text, kind = '') => {
    if (el.note.textContent !== text) el.note.textContent = text;
    state.noteKind = kind;
    el.note.dataset.kind = kind;
  };

  // 가루: 직접 입력(소수점 2자리, 예: 0.01) · 빠른 선택 버튼 · 마우스 스크롤(0.1 g 아래는 0.01 g, 그 위는 0.1 g 씩)
  el.solute?.addEventListener('wheel', (event) => {
    event.preventDefault();
    const now = Number(el.solute.value) || 0;
    const up = event.deltaY < 0;
    const step = (up ? now >= 0.1 : now > 0.1) ? 0.1 : 0.01;
    const next = Math.min(200, Math.max(0, Math.round((now + (up ? step : -step)) * 100) / 100));
    el.solute.value = String(next);
    el.solute.dispatchEvent(new Event('input', { bubbles: true }));
  }, { passive: false });
  root.querySelectorAll('[data-solute]').forEach((chip) => chip.addEventListener('click', () => {
    if (!el.solute || el.solute.disabled) return;
    el.solute.value = chip.dataset.solute;
    el.solute.dispatchEvent(new Event('input', { bubbles: true }));
  }));
  el.solute?.addEventListener('change', () => {        // 손으로 친 값은 소수점 2자리로
    const v = Number(el.solute.value);
    if (Number.isFinite(v) && el.solute.value !== '') el.solute.value = String(Math.round(v * 100) / 100);
  });
  el.form.addEventListener('input', syncOutputs);
  el.form.addEventListener('change', syncOutputs);
  // MIC 가 꺼져 있으면 패널을 접어 두고, 필요할 때 직접 펼쳐 볼 수 있게 합니다.
  el.fold?.addEventListener('click', () => {
    state.expanded = !state.expanded;
    paint();
  });
  el.mode.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    for (const other of el.mode.querySelectorAll('button')) other.setAttribute('aria-pressed', 'false');
    button.setAttribute('aria-pressed', 'true');
    paintSegments();
    paintModeText();
    paintRef();
  });
  // RUNNING(작업자 판단): 팀원이 보고 다 섞였다고 판단할 때 '교반 정지'를 누릅니다(그 시간이 기준값).
  let refCache = null;   // /api/results 의 settings(기준값·고정 시간)
  const MODE_HELP = {
    fixed: 'RUNNING: 다 섞였다고 보이면 PAUSE. 덜 섞였으면 START 로 다시(최대 5번). STOP 을 누르면 마지막 PAUSE 가 실험 끝.',
    clear: '맹물: 가루 없이 물만 넣고 START → 30초 뒤 자동으로 멈추고 맑은 물 값을 저장해요(실험 기록 버튼 안 눌러도 됨)',
    reference: '기준: 한 번 누르면 기계가 3번 반복 — 길게 교반(기본 180초) → 자동 PAUSE → 더 안 가라앉으면(20초 동안 0.02 V 아래, 최대 3분) 자동 STOP → 5초 뒤 다음. 끝나면 기준값·대기 시간 자동 저장. STOP 누르면 중단',
    timed: '고정 시간(비교용): START 뒤 @@T@@초 돌리고 멈춤 → 30초 확인해서 합격/불합격만 기록(다시 교반 없음)',
    rule: 'RULE: START 뒤 최소 시간(30~60초) + 도달률 95~105% + 10초 안정 → 자동 정지 → 30초 확인, 불합격이면 다시 교반',
    ai: 'AI는 멈춘 뒤 첫 2초와 최근 2초를 비교합니다. 품질 미달이고 재시작 확률이 90% 이상이면 조기 재교반합니다. 최종 품질은 10초에 확인합니다.',
  };
  /** 버튼 글자: RUNNING = START · PAUSE · STOP, RULE/AI = 교반 시작 · 비상 정지. 실험 중이면 그 실험의 모드 기준. */
  function paintButtons() {
    const active = state.status?.active;
    const mode = active?.status === 'RUNNING' ? (active.payload?.control_mode ?? readForm().control_mode)
      : readForm().control_mode;
    const fixed = ['fixed', 'clear', 'reference'].includes(mode);   // 맹물·기준도 RUNNING 과 같은 조작
    const pause = state.status?.mic?.pause ?? null;
    const paused = Boolean(fixed && pause?.paused);
    const startText = !fixed ? '교반 시작'
      : paused ? `START (다시 ${pause.resumes_left ?? 0}/${pause.max_resumes ?? 5})` : 'START';
    if (el.start.textContent !== startText) el.start.textContent = startText;
    el.stop.textContent = fixed ? 'STOP' : '비상 정지';
    if (el.pause) el.pause.hidden = !fixed;
    return { fixed, paused, pause };
  }

  function paintModeText() {
    const active = state.status?.active;
    const mode = active?.status === 'RUNNING' ? (active.payload?.control_mode ?? readForm().control_mode)
      : readForm().control_mode;
    paintButtons();
    const help = document.getElementById('live-mode-help');
    if (help) help.textContent = (MODE_HELP[mode] ?? '').replace('@@T@@', String(refCache?.timed_seconds ?? 600));
    if (help && mode === 'ai' && useCycles()) help.textContent = 'AI는 상부 탁도 변화 모양을 보고, 섞이면 멈추고 다시 움직이면 짧게 다시 돌립니다(최대 5번).';
    paintRule();
  }

  /* RULE 상세 목표: 기본은 접어 두고 [상세 목표 설정 ▾] 를 눌렀을 때만 엽니다. */
  const ruleToggle = root.querySelector('#rule-toggle');
  let ruleOpen = false;
  function paintRule() {
    if (!rulePanel) return;
    const isRule = readForm().control_mode === 'rule';
    if (ruleToggle) {
      ruleToggle.hidden = !isRule;
      ruleToggle.setAttribute('aria-expanded', String(isRule && ruleOpen));
      ruleToggle.textContent = ruleOpen ? '상세 목표 설정 ▴' : '상세 목표 설정 ▾';
    }
    rulePanel.hidden = !(isRule && (ruleOpen || !ruleToggle));
    if (!rulePanel.hidden) loadRule();
    paintAi();
  }

  /* ── AI 지도학습 패널: 샘플 수 · 모델 정확도 · [학습하기] ───────────── */
  const ai = {
    panel: root.querySelector('#ai-panel'), samples: root.querySelector('#ai-samples'),
    need: root.querySelector('#ai-need'), model: root.querySelector('#ai-model'),
    train: root.querySelector('#ai-train'), msg: root.querySelector('#ai-msg'),
  };
  let aiTimer = null;
  const useCycles = () => state.mode === 'mic_local' && readForm().material === 'caco3';
  let cycleData = null;
  function cycleProfile() {
    const f = readForm();
    if (cycleData?.last?.ok === false) return null;
    return cycleData?.model?.profiles?.find((p) =>
      p.water_l === Number(f.water_l.toFixed(3)) && p.solute_g === Number(f.solute_g.toFixed(2)));
  }
  function paintCycles() {
    // 양 모르는 AI: 작업자가 RUNNING 에서 멈춘 순간의 탁도 '모양'을 배워서 멈춤(가루 양 입력과 무관)
    const sh = cycleData?.shape;
    const lim = sh?.limits ?? { slope: 0.02, spread: 0.04, drift: 0.05, restart: 0.10, restir_s: 30 };
    const pct = (x) => `${(x * 100).toFixed(1)}%`;
    const details = root.querySelector('#cycle-details');
    if (details) details.hidden = true;
    ai.samples.textContent = sh?.learned
      ? `기준 실험 ${sh.ref_runs ?? 0}회 + RUNNING ${sh.runs}회에서 배움 (멈춘 순간 ${sh.stops}개 · 다시 START ${sh.restarts ?? 0}개)`
      : '아직 배운 기록 없음 → 기본값 사용';
    ai.need.textContent = '가루·물 양은 몰라도 돼요. 섞이면 멈추고, 탁도가 움직이면 다시 돌려요(멈췄다 돌았다 → 전력 절약).';
    ai.model.textContent = `정지 후 10초에 초기 안정성을 판정하고 30초 변화는 따로 기록해요. 재교반하면 마지막 정지를 기준으로 다시 판정해요.`
      + (sh?.clf_info ? ` · ${sh.clf_info.engine === 'pytorch' ? 'PyTorch 신경망' : '로지스틱 회귀'}이 멈춤 판단(섞임 확률 ≥ 80%) · 샘플 ${sh.clf_info.samples}개 · 처음 보는 실험 정확도 ${sh.clf_info.accuracy ?? '—'}%` : ' · 신경망 없음(샘플 부족) → 위 기준값으로 멈춤')
      + (sh?.trained_at ? ` · ${new Date(sh.trained_at).toLocaleString('ko-KR')}` : '');
  }
  function paintCyclesOld() {
    const p = cycleProfile();
    const model = cycleData?.model;
    const max = cycleData?.max_restirs;
    const details = root.querySelector('#cycle-details');
    const list = root.querySelector('#cycle-bands');
    if (details) details.hidden = !p;
    ai.samples.textContent = p ? `이 배합 실측 ${p.runs}회 · ${p.pairs}쌍` : '이 배합의 회차 기준 없음';
    ai.need.textContent = model ? `전체 RUNNING ${model.manual}회 검토 · ${model.engine} 중앙값 회귀` : '';
    if (!p || max == null) {
      ai.model.textContent = max == null ? 'MIC 설정과 연결을 확인해 주세요.'
        : '회차 학습을 눌러 주세요. 기록이 부족하면 같은 배합으로 RUNNING에서 PAUSE → START를 기록하고 마지막 PAUSE 후 STOP을 누르세요.';
      return;
    }
    const selected = [...p.stages.slice(0, -1).slice(0, max), p.stages[p.stages.length - 1]];
    ai.model.textContent = `정지 순서 ${selected.map((s) => s.index).join(' → ')}회차 · 자동 재시작 최대 ${selected.length - 1}회 · ${new Date(model.trained_at).toLocaleString('ko-KR')}`
      + (selected.length < p.stages.length ? ' · 설정 상한에 따라 중간 회차 일부를 건너뜁니다.' : '')
      + (p.stages.some((s) => s.n < 3) ? ' · 실측이 3건 미만인 회차가 있습니다.' : '');
    const v = ([x, tol]) => `${x.toFixed(4)} ± ${tol.toFixed(4)} V`;
    list?.replaceChildren(...p.stages.map((s) => {
      const row = document.createElement('li');
      row.textContent = `정지 ${v(s.a)}` + (s.b
        ? ` · 재시작 ${v(s.b)} · 변화율 ${(100*s.delta[0]).toFixed(2)}% ± ${(100*s.delta[1]).toFixed(2)}%p`
        : ' · 최종 확인') + ` · ${s.n}건` + (selected.includes(s) ? '' : ' (건너뜀)');
      return row;
    }));
  }
  async function loadCycles() {
    clearTimeout(aiTimer);
    try {
      const r = await fetch('/api/ml/cycles', { cache: 'no-store', signal: AbortSignal.timeout(8000) });
      if (!r.ok) throw new Error(String(r.status));
      const data = await r.json();
      if (!useCycles()) return;
      cycleData = data;
      paintCycles();
      if (window.AIViz?.isOpen()) window.AIViz.update(data.progress ?? { stage: "done", message: data.last?.message }, Boolean(data.training));
      ai.train.disabled = Boolean(data.training);
      ai.train.textContent = data.training ? '학습 중…' : '모양 학습';
      ai.msg.textContent = data.training ? '이전 실험까지 다시 계산 중…' : (data.last?.message ?? '');
      if (data.training) aiTimer = setTimeout(loadAi, window.AIViz?.isOpen() ? 400 : 1200);
    } catch {
      cycleData = null;
      ai.samples.textContent = '회차 학습 상태를 읽지 못했습니다.';
      ai.model.textContent = '업데이트 후 MIC 서버를 다시 시작해 주세요.';
      ai.train.disabled = true;
    }
    paint();
  }
  const recipeLimit = root.querySelector('#live-recipe-limit');
  recipeLimit?.addEventListener('change', paintAi);
  function paintAi() {
    if (!ai.panel) return;
    const show = readForm().control_mode === 'ai';
    const noAmount = show && useCycles() && !recipeLimit?.checked;
    for (const id of ['live-amount', 'live-amount-chips']) {
      const node = root.querySelector(`#${id}`);
      if (node) node.hidden = noAmount;
    }
    const unknown = root.querySelector('#live-amount-unknown');
    if (unknown) unknown.hidden = !(show && useCycles());
    if (noAmount && el.ref) el.ref.textContent = '';
    ai.panel.hidden = !show;
    const cycles = useCycles();
    if (cycles) ai.train.textContent = '모양 학습';
    ai.panel.querySelectorAll('[data-legacy-ai]').forEach((node) => { node.hidden = cycles; });
    const info = root.querySelector('#cycle-info');
    if (info) info.hidden = !cycles;
    const details = root.querySelector('#cycle-details');
    if (details) details.hidden = true;
    if (show) loadAi();
  }
  function aiModelText(m, torchInfo) {
    const tip = torchInfo && !torchInfo.ok ? ' (이 MIC 에 PyTorch 없음 → 학습하면 기본 로지스틱으로)' : '';
    if (!m) return `학습된 모델 없음(또는 예전 모델) → 학습 전에는 RULE 방식으로 멈춰요.${tip}`;
    const acc = m.cv_accuracy == null ? '—' : `${m.cv_accuracy}%`;
    const base = m.baseline_accuracy == null ? '' : ` (모두 한쪽으로 찍으면 ${m.baseline_accuracy}%)`;
    const fs = m.false_stops == null ? '' : ` · 불합격인데 멈추라 한 횟수 ${m.false_stops}/${m.tested_fails ?? '—'}`;
    const head = m.engine === 'pytorch'
      ? `PyTorch 모델${m.torch_version ? ` ${m.torch_version}` : ''} · MIC에서 학습`
      : `기본 로지스틱 모델 · MIC에서 학습${m.fallback ? ' (PyTorch 없음)' : ''}`;
    const n = m.real_samples != null
      ? `샘플 ${m.train_samples ?? m.samples} (실측 ${m.real_samples} + 증강 ${m.aug_samples ?? 0}) · 재시작 ${m.resumes ?? 0}건 / 대기 ${m.waits ?? 0}건${m.resumes && m.waits ? '' : ' (행동 모델 없음)'}`
      : `샘플 ${m.samples}개`;
    const amt = m.amount_cv_accuracy == null ? '' : ` · 처음 보는 양 정확도 ${m.amount_cv_accuracy}%`;
    return `${head} · ${n} · 실험 ${m.runs}회 · 정확도 ${acc}${base}${fs}${amt} (실측만, 실험 1개씩 통째로 빼고 시험) · ${m.trained_at ?? ''}`;
  }
  async function loadAi() {
    if (!ai.panel) return;
    if (useCycles()) return loadCycles();
    try {
      const response = await fetch('/api/ml', { cache: 'no-store', signal: AbortSignal.timeout(8000) });
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      if (useCycles()) return;
      ai.samples.textContent = `멈춤 샘플 ${data.samples}/${data.min_samples}개`;
      ai.need.textContent = data.enough ? `(실험 ${data.runs}회 · 합격 ${data.holds} / 불합격 ${data.samples - data.holds})`
        : '데이터 부족 — 기준값 만든 양으로 RUNNING: PAUSE 10초 이상씩 여러 번(일찍도, 늦게도)';
      const rule = data.stop_rule;
      ai.model.textContent = aiModelText(data.model, data.torch) + (rule
        ? ` · 멈춤 기준: 합격 확률 ${Math.round(rule.threshold * 100)}% 이상 ${rule.consecutive}초 연속 (비교 실험 중엔 바꾸지 마세요)` : '')
        + (data.advice ? ` · ${data.advice}` : '');
      ai.train.disabled = Boolean(data.training) || !data.enough;
      ai.train.textContent = data.training ? '학습 중…' : '학습하기';
      if (data.last?.message && !data.training) ai.msg.textContent = data.last.message;
      clearTimeout(aiTimer);
      if (data.training) aiTimer = setTimeout(loadAi, 1500);
    } catch {
      ai.samples.textContent = '—';
      ai.need.textContent = 'MIC 에서만 학습할 수 있어요';
      ai.train.disabled = true;
    }
  }
  ai.train?.addEventListener('click', async () => {
    ai.train.disabled = true;
    ai.msg.textContent = '학습 시작…';
    if (useCycles()) window.AIViz?.open();
    const pin = document.getElementById('live-pin')?.value ?? '';
    try {
      const response = await fetch(useCycles() ? '/api/ml/cycles/train' : '/api/ml/train', {
        method: 'POST', headers: { 'content-type': 'application/json', ...(pin ? { 'x-exhibition-pin': pin } : {}) },
        body: '{}', signal: AbortSignal.timeout(8000),
      });
      const data = await response.json().catch(() => ({}));
      ai.msg.textContent = data.message ?? '';
      if (!response.ok && response.status !== 409) {
        ai.train.disabled = false;
        return;
      }
      if (useCycles()) {
        cycleData = { ...cycleData, training: true };
        paint();
      }
    } catch {
      ai.msg.textContent = '학습 요청 실패';
    }
    setTimeout(loadAi, window.AIViz?.isOpen() ? 300 : 800);
  });
  ruleToggle?.addEventListener('click', () => {
    ruleOpen = !ruleOpen;
    paintRule();
  });

  /* ── RULE 목표 입력칸: 지금 설정값을 채우고, 시작할 때 저장 ─────────── */
  const rulePanel = root.querySelector('#rule-panel');
  const ruleHint = root.querySelector('#rule-hint');
  const ruleInputs = rulePanel ? [...rulePanel.querySelectorAll('input[data-key]')] : [];
  let ruleLoaded = false;
  async function loadRule() {
    if (ruleLoaded) return;
    try {
      const response = await fetch('/api/results', { cache: 'no-store', signal: AbortSignal.timeout(5000) });
      if (!response.ok) return;
      const data = await response.json();
      ruleLoaded = true;
      for (const input of ruleInputs) {
        const v = data.settings?.[input.dataset.key];
        input.value = v === null || v === undefined ? '' : String(v);
      }
      const hint = data.hint;
      if (ruleHint && hint && Number.isFinite(hint.stop_turbidity_v)) {
        const v = Number(hint.stop_turbidity_v).toFixed(2);
        ruleHint.hidden = false;
        ruleHint.innerHTML = '';
        ruleHint.append(`작업자가 멈춘 시점 탁도 (최근 RUNNING${hint.label ? ' · ' + hint.label : ''}): ${v} V`);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'rule-hint-btn';
        btn.textContent = '목표로 쓰기 (±0.2 V)';
        btn.addEventListener('click', () => {
          const lo = rulePanel.querySelector('[data-key="turbidity_top_min"]');
          const hi = rulePanel.querySelector('[data-key="turbidity_top_max"]');
          lo.value = (Number(v) - 0.2).toFixed(2);
          hi.value = (Number(v) + 0.2).toFixed(2);
        });
        ruleHint.append(btn);
      }
      // 맑은 물(용질 0 g)로 돌린 가장 최근 실험의 평균 탁도 → 맑은 물 기준값
      const clear = (data.runs ?? []).find((r) => r.solute_g === 0 && Number.isFinite(r.avg_turbidity_v));
      if (ruleHint && clear) {
        const v = Number(clear.avg_turbidity_v).toFixed(3);
        const line = document.createElement('span');
        line.className = 'rule-hint-line';
        line.textContent = `맑은 물 실험(용질 0 g) 평균 탁도: ${v} V`;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'rule-hint-btn';
        btn.textContent = '맑은 물 기준값에 넣기';
        btn.addEventListener('click', () => {
          rulePanel.querySelector('[data-key="clear_water_v"]').value = v;
        });
        line.append(btn);
        ruleHint.hidden = false;
        ruleHint.append(line);
      }
    } catch { /* MIC 서버가 아니면(시뮬레이터) 입력칸만 비워 둡니다 */ }
  }
  async function saveRule() {
    if (!rulePanel || readForm().control_mode !== 'rule' || !ruleLoaded) return true;
    const body = {};
    for (const input of ruleInputs) body[input.dataset.key] = input.value.trim();
    try {
      const response = await fetch('/api/settings', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body), signal: AbortSignal.timeout(6000),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok || !payload?.ok) {
        setNote(`RULE 목표 저장 실패: ${payload?.message ?? response.status}`, 'error');
        return false;
      }
      return true;
    } catch {
      setNote('RULE 목표를 저장하지 못했습니다.', 'error');
      return false;
    }
  }
  paintModeText();
  el.form.addEventListener('submit', (event) => {
    event.preventDefault();
    send(paintButtons().paused ? 'RESUME' : 'START');
  });
  el.stop.addEventListener('click', () => send('STOP'));
  el.pause?.addEventListener('click', () => send('PAUSE'));
  el.powder?.addEventListener('click', () => send('POWDER'));

  /* 기준값: 지금 입력한 물·가루 양에 저장된 기준값이 있는지 (RULE 판정에 씀) */
  async function loadRefs() {
    try {
      const r = await fetch('/api/results', { cache: 'no-store', signal: AbortSignal.timeout(8000) });
      if (r.ok) refCache = (await r.json()).settings ?? null;
    } catch { /* MIC 가 아니면 조용히 */ }
    paintWait();
    paintRef();
    paintModeText();
  }
  /* ── 대기 시간(W분): 실험이 끝나면 모터 끈 채 가라앉는 걸 지켜봄 ───────────── */
  const waitInput = root.querySelector('#live-wait');
  const waitMsg = root.querySelector('#live-wait-msg');
  const settleBox = root.querySelector('#live-settle');
  function paintWait() {
    if (!waitInput || document.activeElement === waitInput) return;
    const w = refCache?.settle_minutes;
    waitInput.value = Number(w) > 0 ? String(w) : '';
    if (waitMsg) waitMsg.textContent = Number(w) > 0 ? ' · 실험이 끝나면 이만큼 가라앉히며 기록' : ' · 아직 없음 (기준 실험을 하면 자동으로 들어가요)';
  }
  waitInput?.addEventListener('change', async () => {
    const v = waitInput.value.trim() === '' ? 0 : Number(waitInput.value);
    try {
      const r = await fetch('/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ settle_minutes: v }) });
      const data = await r.json();
      if (waitMsg) waitMsg.textContent = r.ok ? ' · 저장했어요' : ` · ${data.message ?? '저장 실패'}`;
      if (r.ok) refCache = data.settings ?? refCache;
    } catch { if (waitMsg) waitMsg.textContent = ' · MIC 에서만 저장돼요'; }
  });
  function paintSettle(info, ra) {
    if (!settleBox) return;
    settleBox.hidden = !info && !ra;
    if (ra && ra.phase !== 'settle') {
      const t = ra.phase === 'stir' ? `기준 실험 ${ra.cycle}/${ra.total} · 교반 중 ${Math.round(ra.ran_s ?? 0)}/${Math.round(ra.stir_s ?? 0)}초 (끝나면 자동 PAUSE)`
        : ra.phase === 'gap' ? `기준 실험 ${ra.cycle - 1}/${ra.total} 끝 · 곧 다음 기준 실험 시작 (${Math.ceil(ra.next_in_s ?? 0)}초)`
          : `기준 완료 ✓ ${ra.total}번 끝 · 기준값·대기 시간 자동 저장 (기준값 메뉴에서 확인)`;
      if (settleBox.textContent !== t) settleBox.textContent = t;
      settleBox.dataset.ready = ra.phase === 'done' ? 'true' : 'false';
      return;
    }
    if (!info) return;
    const left = Math.max(0, Math.round(info.left_s ?? 0));
    const mmss = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
    const diff = Number.isFinite(info.diff_v) ? ` · 맹물 값과 차이 ${info.diff_v >= 0 ? '+' : ''}${info.diff_v.toFixed(3)} V` : ' · 맹물 값 없음';
    if (info.kind === 'reference') {
      const t = !Number.isFinite(info.diff_v) ? `가라앉는 중… 20초 동안 더 안 변하면 자동 STOP · 최대 ${mmss} 남음`
        : `${ra ? `기준 실험 ${ra.cycle}/${ra.total} · ` : ''}가라앉는 중… 맹물 값과 ${Math.abs(info.diff_v).toFixed(3)} V 차이 · 20초 동안 더 안 변하면(0.02 V 아래) 자동 STOP · 기다린 ${Math.round(info.waited_s ?? 0)}초 · 최대 ${mmss} 남음`;
      if (settleBox.textContent !== t) settleBox.textContent = t;
      settleBox.dataset.ready = info.near ? 'true' : 'false';
      return;
    }
    const ready = info.near || left === 0;
    const text = ready ? `준비 완료 ✓ (더 안 가라앉음)${diff} · 남은 대기 ${mmss} · 바로 START 해도 돼요`
      : `가라앉는 중 · 남은 시간 ${mmss}${diff}`;
    if (settleBox.textContent !== text) settleBox.textContent = text;
    settleBox.dataset.ready = ready ? 'true' : 'false';
  }

  /* 처음 보는 양: 같은 물 양의 바로 아래·위 기준값을 직선으로 이음 (mlstop.interpolate_reference 와 같은 계산) */
  function interpolateRef(refs, waterL, soluteG) {
    const w = Number(waterL).toFixed(3);
    const g = Number(soluteG);
    const pts = (refs ?? []).filter((r) => Number(r.water_l).toFixed(3) === w && Number(r.solute_g) > 0
      && Number(r.turb_v) > 0);
    const lo = pts.filter((r) => Number(r.solute_g) < g).sort((a, b) => b.solute_g - a.solute_g)[0];
    const hi = pts.filter((r) => Number(r.solute_g) > g).sort((a, b) => a.solute_g - b.solute_g)[0];
    if (!lo || !hi) return null;
    const k = (g - lo.solute_g) / (hi.solute_g - lo.solute_g);
    return { interpolated: true, from_g: [Number(lo.solute_g), Number(hi.solute_g)], solute_g: g,
      turb_v: Number(lo.turb_v) + k * (Number(hi.turb_v) - Number(lo.turb_v)),
      n: Math.min(Number(lo.n) || 0, Number(hi.n) || 0) };
  }

  function paintRef() {
    if (!el.ref) return;
    const f = readForm();
    if (useCycles() && ['ai', 'fixed'].includes(f.control_mode)) {
      el.ref.textContent = '';
      if (f.control_mode === 'ai' && cycleData) paintCycles();
      return;
    }
    if (!refCache || !(f.solute_g > 0)) { el.ref.textContent = ''; return; }
    const key = (w, g) => `${Number(w).toFixed(3)}|${Number(g).toFixed(2)}`;
    const ref = (refCache.references ?? []).find((r) => key(r.water_l, r.solute_g) === key(f.water_l, f.solute_g))
      ?? (['clear', 'reference'].includes(f.control_mode) ? null : interpolateRef(refCache.references, f.water_l, f.solute_g));
    el.ref.dataset.has = ref ? 'true' : 'false';
    const refTitle = (r) => r.interpolated
      ? `<b>기준값 (가루 ${Number(f.solute_g)} g, ${r.from_g[0]} g·${r.from_g[1]} g 기준값을 이어서 계산)</b>`
      : `<b>기준값 (가루 ${Number(r.solute_g)} g) 적용</b>`;
    el.ref.innerHTML = ref
      ? `${refTitle(ref)} · ${Number(ref.turb_v).toFixed(3)} V (${ref.n}회) · ` + (state.powder?.marked
        ? `맹물 ${state.powder.clear_v == null ? '—' : Number(state.powder.clear_v).toFixed(3) + ' V'} · 도달률 판정 중`
        : (Number.isFinite(refCache.clear_water_v) ? `맹물 ${Number(refCache.clear_water_v).toFixed(3)} V` : '맹물 값 없음 → 먼저 <b>[맹물]</b> 모드로 30초'))
      : (['clear', 'reference'].includes(f.control_mode) ? '이 양의 기준값 없음 → 지금 [기준]으로 만들면 돼요'
        : '이 양의 기준값이 없어서 <b>시작할 수 없어요</b> → 먼저 [기준] · <a href="/reference">기준값 보기</a>');
  }
  el.form.addEventListener('input', (event) => {
    if (event.target.name === 'lmaterial') paintModeText();
    paintRef();
    if (readForm().control_mode === 'ai') paint();
  });
  loadRefs();

  /* ── 명령 전송 ─────────────────────────────────────────────────────── */
  async function send(action) {
    if (state.busy || state.mode === 'sim_only') return;
    const body = action === 'START' ? { action, ...readForm() } : { action };
    if (body.control_mode === 'ai' && useCycles()) {
      body.control_mode = 'ai_shape';   // 가루 양과 무관하게 '섞인 모양'이면 멈춤
      if (!recipeLimit?.checked) Object.assign(body, { amount_unknown: true, water_l: 1, solute_g: 0 });   // 양 입력 없음 → 센서만
    }
    const quiet = { PAUSE: '일시정지 신호를 보내는 중입니다…', RESUME: '다시 시작 신호를 보내는 중입니다…',
      POWDER: '가루 넣음을 기록하는 중입니다…' };
    if (state.pinRequired) {
      const pin = el.pin.value.trim();
      if (action === 'START' && !pin) {
        setNote('운영 PIN 을 입력해 주세요.', 'warn');
        el.pin.focus();
        return;
      }
      body.pin = pin;
    }
    if (action === 'START' && !(await saveRule())) return;
    state.busy = true;
    paint();
    setNote(quiet[action] ?? (action === 'START' ? '시작 신호를 보내는 중입니다…' : '정지 신호를 보내는 중입니다…'), 'pending');
    try {
      const response = await fetch('/api/command', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(8000),
      });
      const payload = await response.json().catch(() => null);
      if (response.ok && payload?.ok) {
        setNote(payload.message ?? '명령을 보냈습니다.', action === 'STOP' ? 'stop' : 'ok');
      } else {
        setNote(payload?.message ?? '명령을 처리하지 못했습니다.', response.status === 409 ? 'locked' : 'error');
      }
    } catch {
      setNote('명령을 보내지 못했습니다. 네트워크를 확인해 주세요.', 'error');
    } finally {
      state.busy = false;
      await refresh({ immediate: true });
    }
  }

  /* ── 상태 반영 ─────────────────────────────────────────────────────── */
  function paintLiveProb() {
    const box = root.querySelector('#ai-live');
    if (!box) return;
    const show = readForm().control_mode === 'ai' && useCycles();
    box.hidden = !show;
    if (show) window.AIViz?.drawLive(root.querySelector('#ai-live-chart'), 0.8);
  }
  function paint() {
    paintLiveProb();
    const status = state.status;
    const mic = status?.mic ?? null;
    const online = mic?.online === true;
    const active = status?.active ?? null;
    const pending = status?.stop ?? null;
    const running = Boolean(active);

    el.device.dataset.state = !mic ? 'unknown' : online ? 'online' : 'offline';
    el.deviceText.textContent = !mic
      ? 'MIC 연결 확인 중'
      : online
        ? `MIC 온라인 · ${fmtAge(mic.age_s)}`
        : `MIC 오프라인 · ${fmtAge(mic.age_s)}`;

    let stateText = '대기';
    let detail = '교반 시작을 누르면 실제 모터가 돌아갑니다.';
    let kind = 'idle';
    if (!mic) {
      stateText = 'MIC 대기';
      detail = '현장 에이전트(mic/agent.py)가 켜지면 표시됩니다.';
      kind = 'offline';
    } else if (!online) {
      stateText = 'MIC 오프라인';
      detail = '마지막 생존 신호가 오래되었습니다. 시작할 수 없습니다.';
      kind = 'offline';
    } else if (pending) {
      stateText = '정지 처리 중';
      detail = '정지 명령을 MIC 가 받아 처리하고 있습니다.';
      kind = 'stop';
    } else if (active?.status === 'PENDING') {
      stateText = '시작 전달 중';
      detail = 'MIC 가 시작 명령을 받아 모터를 올리는 중입니다.';
      kind = 'pending';
    } else if (active?.status === 'RUNNING' && mic?.shape) {
      const c = mic.shape;
      window.AIViz?.pushLive(active.id ?? mic.batch_id ?? 'run', c);
      stateText = c.off ? 'AI: 멈추고 지켜보는 중 (전력 0)' : c.restir ? `AI: 탁도가 움직여 다시 교반 (${c.restirs}회)` : 'AI 교반 중';
      detail = `${c.message ?? ''}` + (c.slope == null ? '' : ` · 10초 변화 ${(c.slope * 100).toFixed(1)}% · 흔들림 ${(c.spread * 100).toFixed(1)}%`)
        + (c.p == null ? '' : ` · 섞임 확률 ${Math.round(c.p * 100)}%`)
        + (c.power_var == null ? '' : ` · 전력 출렁임 ${(c.power_var * 100).toFixed(0)}%`)
        + (c.temp_c == null ? '' : ` · 물 ${c.temp_c.toFixed(1)} °C`);
      kind = c.off ? 'pending' : 'running';
    } else if (active?.status === 'RUNNING' && mic?.cycle) {
      const c = mic.cycle;
      stateText = c.off ? '자동 정지 중 · 재시작 가능' : '회차 교반 중';
      detail = `${c.index}회차 · ${c.message}` + (c.recent == null ? '' : ` · 최근 ${c.recent.toFixed(4)} V`);
      kind = c.off ? 'pending' : 'running';
    } else if (active?.status === 'RUNNING' && mic?.pause?.paused) {
      stateText = '일시정지';
      detail = `모터 꺼짐 · 다시 시작 ${mic.pause.resumes_left ?? 0}번 남음 · 지금 STOP 을 누르면 여기가 실험 끝`;
      kind = 'pending';
    } else if (active?.status === 'RUNNING') {
      stateText = '현재 운전 중 (잠금)';
      detail = `${String(active.payload?.material ?? '').startsWith('caco3') ? '탄산칼슘' : '소금물'} ${active.payload?.water_l ?? '—'} L · 교반 세기 ${active.payload?.target_rpm_pct ?? '—'}%`;
      kind = 'running';
    } else if (status?.batch?.status === 'RUNNING') {
      stateText = '교반 중';
      detail = `현장 배치 ${status.batch.id} 가 돌고 있습니다.`;
      kind = 'running';
    }
    if (state.stateText !== stateText) el.stateText.textContent = stateText;
    state.stateText = stateText;
    state.detailText = detail;
    state.runStartedAt = kind === 'running' && active?.started_at ? Date.parse(active.started_at) : null;
    const shown = state.runStartedAt
      ? `${detail} · 경과 ${clock((Date.now() - state.runStartedAt) / 1000)}` : detail;
    if (el.stateDetail.textContent !== shown) el.stateDetail.textContent = shown;
    if (state.runStartedAt) tickElapsed();
    el.state.dataset.kind = kind;

    if (el.pinField.hidden === state.pinRequired) el.pinField.hidden = !state.pinRequired;

    // MIC 오프라인·미확인 상태에서는 패널을 컴팩트 배지로 접어
    // 모바일 첫 화면에 SIMULATOR 가 바로 보이게 합니다(11-30 지적).
    const foldable = !online && !running;
    if (online) state.expanded = false;
    const folded = foldable && !state.expanded;
    root.classList.toggle('is-folded', folded);
    if (el.fold) {
      el.fold.hidden = !foldable;
      el.fold.textContent = folded ? '제어 패널 펼치기' : '제어 패널 접기';
      el.fold.setAttribute('aria-expanded', String(!folded));
    }
    if (el.foldNote) el.foldNote.hidden = !folded;
    state.liveActive = !folded;
    syncSim();
    if (el.title) {
      // 위쪽 제목도 상태에 맞게(START 뒤에 '버튼을 누르면…' 이 남지 않게)
      const title = folded ? 'MIC가 연결되면 실제 교반을 시작할 수 있습니다'
        : mic?.settle ? (mic.settle.near || !(mic.settle.left_s > 0) ? '준비 완료 · 다음 실험 가능' : '가라앉는 중 (모터 꺼짐)')
        : kind === 'pending' && mic?.cycle?.off ? '모터 정지 중 · 자동 재시작 가능'
        : kind === 'running' ? '교반 진행 중…' : kind === 'pending' && mic?.pause?.paused ? '일시정지 중'
          : kind === 'pending' ? '교반 시작 중…' : kind === 'stop' ? '정지 처리 중…' : liveTitle;
      if (el.title.textContent !== title) el.title.textContent = title;
    }

    const buttons = paintButtons();
    if (running !== state.wasRunning) { state.wasRunning = running; paintModeText(); if (!running) setTimeout(loadRefs, 3000); }
    el.start.disabled = buttons.paused
      ? state.busy || !online || !((buttons.pause?.resumes_left ?? 0) > 0)
      : state.busy || !online || running || !mic
        || (readForm().control_mode === 'ai' && useCycles() && (!cycleProfile() || cycleData.training || cycleData.max_restirs == null));
    if (el.pause) el.pause.disabled = state.busy || !online || !running || buttons.paused || !buttons.fixed;
    if (el.powder) {
      paintSettle(mic?.settle ?? null, mic?.ref_auto ?? null);
      const marked = Boolean(mic?.powder?.marked);
      const prev = state.powder?.marked;
      state.powder = running ? (mic?.powder ?? null) : null;
      if (Boolean(state.powder?.marked) !== Boolean(prev)) paintRef();
      el.powder.hidden = true;   // 비커를 다시 쓰므로 [가루 넣음] 대신 [맹물] 모드 값 사용(숨김)
      el.powder.disabled = state.busy || !online || buttons.paused;
    }
    el.stop.disabled = state.busy;
    el.form.classList.toggle('is-locked', running);
    el.form.setAttribute('aria-busy', String(state.busy));

    const facts = [];
    if (mic) facts.push(`기기 ${escape(mic.id)}`);
    if (status?.batch?.id) facts.push(`최근 배치 ${escape(status.batch.id)}`);
    if (status?.batch?.created_at) facts.push(`배치 시작 ${fmtTime(status.batch.created_at)}`);
    facts.push(status?.mode === 'local' ? '로컬 시뮬레이터'
      : status?.mode === 'mic_local' ? 'MIC 직접 연결 · 인터넷 없이' : 'Neon DB 경유');
    el.facts.innerHTML = facts.map((fact) => `<span>${fact}</span>`).join('');

    const rows = (status?.recent ?? []).map((item) => {
      const label = `${ACTION_TEXT[item.action] ?? item.action} · ${STATUS_TEXT[item.status] ?? item.status}`;
      return `<li data-kind="${escape(item.status)}"><span>${escape(label)}</span>`
        + `<time>${fmtTime(item.created_at)}</time></li>`;
    });
    if (pending) rows.unshift(`<li data-kind="PENDING"><span>정지 · ${STATUS_TEXT[pending.status] ?? pending.status}</span><time>${fmtTime(pending.created_at)}</time></li>`);
    el.history.innerHTML = rows.join('') || '<li data-kind="empty">아직 명령이 없습니다.</li>';
  }

  /* ── 실장비가 켜져 있으면 SIMULATOR 는 접어 둡니다(첫 화면 = 제어 · 그래프 · 결과 비교) ── */
  const sim = document.querySelector('#sim');
  const simFold = document.querySelector('#sim-fold');
  const simFoldBtn = document.querySelector('#sim-fold-btn');
  let simOpen = false;
  function syncSim() {
    if (!sim || !simFold) return;
    const page = location.hash.slice(1);
    const simPage = !(page === 'compare' || page === 'replay' || page === 'sensors');
    const collapse = Boolean(state.visible && state.liveActive && simPage);
    simFold.hidden = !collapse;
    const closed = collapse && !simOpen;
    if (sim.classList.contains('is-collapsed') !== closed) {
      sim.classList.toggle('is-collapsed', closed);
      if (!closed) requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
    }
    if (simFoldBtn) {
      simFoldBtn.textContent = simOpen ? 'SIMULATOR 접기 ▴' : 'SIMULATOR 열기 ▾';
      simFoldBtn.setAttribute('aria-expanded', String(!closed));
    }
  }
  simFoldBtn?.addEventListener('click', () => {
    simOpen = !simOpen;
    syncSim();
  });

  /* ── 폴링 ──────────────────────────────────────────────────────────── */
  async function refresh({ immediate = false } = {}) {
    clearTimeout(state.timer);
    try {
      const response = await fetch('/api/command/status', { cache: 'no-store', signal: AbortSignal.timeout(6000) });
      if (!response.ok) throw new Error('status');
      const status = await response.json();
      state.status = status;
      state.mode = status.mode ?? 'neon';
      state.pinRequired = status.pin_required === true;
      if (state.mode === 'sim_only') {
        hide();
        return;
      }
      syncVisibility();
      paint();
    } catch {
      // 정적 배포에는 이 API 가 없습니다. 시뮬레이터만 보여 줍니다.
      if (!state.status) {
        state.mode = 'sim_only';
        hide();
      } else {
        el.device.dataset.state = 'offline';
        el.deviceText.textContent = '상태를 읽지 못했습니다';
      }
    } finally {
      const wait = document.hidden ? POLL_HIDDEN_MS
        : state.status?.running || state.status?.stop ? POLL_ACTIVE_MS : POLL_IDLE_MS;
      state.timer = setTimeout(() => refresh(), immediate ? 400 : wait);
    }
  }

  /* ── 화면 표시 ─────────────────────────────────────────────────────── */
  function show() {
    if (!state.visible) {
      state.visible = true;
      root.hidden = false;
      requestAnimationFrame(paintSegments);
    }
  }

  function hide() {
    if (state.visible || root.hidden === false) {
      state.visible = false;
      root.hidden = true;
    }
    syncSim();
  }

  const syncVisibility = () => {
    const page = location.hash.slice(1);
    const hiddenPage = page === 'compare' || page === 'replay' || page === 'sensors';
    if (hiddenPage) hide();
    else if (state.mode && state.mode !== 'sim_only') show();
    else if (!state.mode) hide();
    if (page === 'simulator') simOpen = true;          // 메뉴 [시뮬레이터]: 실제 교반 중이어도 펼쳐서 보여줌
    syncSim();
    if (page === 'simulator') requestAnimationFrame(() => sim?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
  };

  window.addEventListener('hashchange', syncVisibility);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh({ immediate: true });
  });

  mountSegments(root);
  paintSegments();
  syncOutputs();
  syncVisibility();
  refresh();
}
