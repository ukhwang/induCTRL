/* AI 학습 창(모달) + 실시간 '섞임 확률' 그래프.
 * - 학습: 기록 모으기 → 신경망 학습(손실 곡선) → 정확도 시험(실험 1개씩 빼고) → 완료(정확도 카운트업)
 * - 신경망 그림(입력 4 → 은닉 8 → 출력 1)에 신호가 흐르는 애니메이션
 * - 교반 중: 섞임 확률 선 + 80% 기준선 + 모터 꺼짐(회색)/다시 교반(주황) 구간
 * 화면 전용(MIC 제어와 무관). window.AIViz 로 live.js 에서 씁니다.
 */
(function () {
  'use strict';
  const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#2c5544';
  const STEPS = [
    ['collect', '기록 모으기', '기준 실험·RUNNING 에서 멈춘 순간과 교반 중 순간을 꺼냄'],
    ['train', '신경망 학습', '섞임(1) / 아직(0) 을 구분하도록 가중치를 조금씩 고침'],
    ['test', '정확도 시험', '실험 1개를 통째로 빼고 학습 → 그 실험으로 맞혀 보기'],
    ['done', '완료', 'MIC 에 저장 · 다음 AI 교반부터 사용'],
  ];
  const stepIndex = (stage) => ({ start: 0, collect: 0, collected: 0, train: 1, test: 2, done: 3 }[stage] ?? 0);

  function el(tag, cls, html) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (html != null) n.innerHTML = html;
    return n;
  }

  /* ── 신경망 그림 (SVG) ─────────────────────────────────────────────── */
  function netSvg() {
    const W = 260, H = 170, layers = [4, 8, 1], xs = [30, 130, 230];
    const labels = ['탁도 변화', '흔들림', '전력 출렁임', '전력 있음'];
    const pos = layers.map((n, li) => Array.from({ length: n }, (_, i) => [xs[li], (H / (n + 1)) * (i + 1)]));
    let edges = '', nodes = '', k = 0;
    for (let li = 0; li < 2; li++) {
      for (const a of pos[li]) for (const b of pos[li + 1]) {
        edges += `<line class="aiv-edge" style="--d:${(k++ % 9) * 0.13}s" x1="${a[0]}" y1="${a[1]}" x2="${b[0]}" y2="${b[1]}"/>`;
      }
    }
    pos.forEach((layer, li) => layer.forEach(([x, y], i) => {
      nodes += `<circle class="aiv-node aiv-l${li}" style="--d:${(i * 0.11).toFixed(2)}s" cx="${x}" cy="${y}" r="${li === 2 ? 9 : 6}"/>`;
      if (li === 0) nodes += `<text class="aiv-lbl" x="${x - 10}" y="${y + 4}" text-anchor="end">${labels[i]}</text>`;
    }));
    nodes += `<text class="aiv-lbl" x="${xs[2] + 14}" y="${H / 2 + 4}">섞임 확률</text>`;
    return `<svg class="aiv-net" viewBox="-70 0 ${W + 120} ${H}" role="img" aria-label="신경망: 입력 4개, 은닉 8개, 출력 1개">${edges}${nodes}</svg>`;
  }

  /* ── 손실 곡선 (캔버스, 그려지는 애니메이션) ───────────────────────── */
  function drawLoss(canvas, losses, frac) {
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 320, h = canvas.clientHeight || 130;
    canvas.width = w * dpr; canvas.height = h * dpr;
    const g = canvas.getContext('2d');
    g.scale(dpr, dpr);
    g.clearRect(0, 0, w, h);
    g.strokeStyle = css('--line'); g.lineWidth = 1;
    for (let i = 1; i < 4; i++) { g.beginPath(); g.moveTo(32, (h - 18) * i / 4); g.lineTo(w - 6, (h - 18) * i / 4); g.stroke(); }
    g.fillStyle = css('--muted'); g.font = '11px system-ui'; g.fillText('손실', 2, 12); g.fillText('학습 횟수 →', w - 70, h - 3);
    if (!losses?.length) return;
    const ys = losses.map((p) => p[1]);
    const max = Math.max(...ys), min = Math.min(...ys, 0);
    const n = Math.max(2, Math.round(losses.length * Math.min(1, frac)));
    const pts = losses.slice(0, n).map(([ep, v], i) => [32 + (w - 40) * (i / Math.max(1, losses.length - 1)),
      6 + (h - 30) * (1 - (v - min) / Math.max(1e-9, max - min))]);
    const grad = g.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, 'rgba(44,85,68,.28)'); grad.addColorStop(1, 'rgba(44,85,68,0)');
    g.beginPath(); g.moveTo(pts[0][0], h - 18);
    pts.forEach(([x, y]) => g.lineTo(x, y));
    g.lineTo(pts[pts.length - 1][0], h - 18); g.closePath(); g.fillStyle = grad; g.fill();
    g.beginPath(); pts.forEach(([x, y], i) => (i ? g.lineTo(x, y) : g.moveTo(x, y)));
    g.strokeStyle = css('--green'); g.lineWidth = 2.2; g.lineJoin = 'round'; g.stroke();
    const [lx, ly] = pts[pts.length - 1];
    g.beginPath(); g.arc(lx, ly, 4, 0, Math.PI * 2); g.fillStyle = css('--orange'); g.fill();
    const last = losses[n - 1];
    g.fillStyle = css('--ink'); g.font = '600 12px system-ui';
    g.fillText(`${last[0]}회 · 손실 ${last[1].toFixed(3)}`, Math.min(lx + 8, w - 120), Math.max(14, ly - 8));
  }

  /* ── 학습 모달 ───────────────────────────────────────────────────── */
  let modal = null, anim = null, shownLosses = 0, countTimer = null;
  function open(engineHint) {
    close(true);
    modal = el('div', 'aiv-backdrop');
    modal.innerHTML = `
      <div class="aiv-card" role="dialog" aria-modal="true" aria-labelledby="aiv-title">
        <header class="aiv-head">
          <span class="aiv-pulse" aria-hidden="true"></span>
          <h2 id="aiv-title">AI 가 배우는 중</h2>
          <span class="aiv-engine">${engineHint || 'MIC 에서 학습'}</span>
          <button class="aiv-x" type="button" aria-label="닫기">✕</button>
        </header>
        <ol class="aiv-steps">${STEPS.map(([k, t, d], i) =>
          `<li data-step="${i}"><b>${i + 1}</b><span><strong>${t}</strong><small>${d}</small></span></li>`).join('')}</ol>
        <div class="aiv-body">
          <div class="aiv-left">${netSvg()}
            <div class="aiv-bars">
              <div><span>섞임 예시</span><i class="aiv-bar aiv-pos"><em style="width:0"></em></i><b class="aiv-npos">—</b></div>
              <div><span>아직 예시</span><i class="aiv-bar aiv-neg"><em style="width:0"></em></i><b class="aiv-nneg">—</b></div>
            </div>
          </div>
          <div class="aiv-right">
            <canvas class="aiv-loss" aria-label="손실 곡선"></canvas>
            <div class="aiv-fold"><span class="aiv-fold-t">정확도 시험 대기</span><i class="aiv-bar"><em style="width:0"></em></i></div>
            <div class="aiv-result" hidden><span>처음 보는 실험 정확도</span><strong class="aiv-acc">0%</strong><p class="aiv-msg"></p></div>
          </div>
        </div>
      </div>`;
    document.body.append(modal);
    requestAnimationFrame(() => modal?.classList.add('is-open'));
    modal.querySelector('.aiv-x').addEventListener('click', () => close());
    modal.addEventListener('click', (e) => { if (e.target === modal) close(); });
    shownLosses = 0;
  }
  function close(now) {
    cancelAnimationFrame(anim); clearInterval(countTimer);
    if (!modal) return;
    const m = modal; modal = null;
    if (now || reduce) { m.remove(); return; }
    m.classList.remove('is-open');
    setTimeout(() => m.remove(), 260);
  }
  function update(progress, training) {
    if (!modal || !progress) return;
    const q = (s) => modal.querySelector(s);
    const step = training ? stepIndex(progress.stage) : 3;
    modal.querySelectorAll('.aiv-steps li').forEach((li, i) => {
      li.classList.toggle('is-done', i < step || (!training && i === 3));
      li.classList.toggle('is-active', i === step && training);
    });
    modal.classList.toggle('is-training', Boolean(training));
    if (progress.engine) q('.aiv-engine').textContent = progress.engine === 'pytorch' ? 'PyTorch 신경망 4→8→1' : '로지스틱 회귀 (PyTorch 없음)';
    if (progress.samples != null) {
      const pos = progress.pos ?? 0, neg = progress.samples - pos, tot = Math.max(1, progress.samples);
      q('.aiv-pos em').style.width = `${(100 * pos / tot).toFixed(1)}%`;
      q('.aiv-neg em').style.width = `${(100 * neg / tot).toFixed(1)}%`;
      q('.aiv-npos').textContent = `${pos}개`; q('.aiv-nneg').textContent = `${neg}개`;
    }
    if (progress.folds) {
      q('.aiv-fold-t').textContent = `정확도 시험 ${progress.fold}/${progress.folds} · 실험 하나씩 빼고 맞혀 보기`;
      q('.aiv-fold em').style.width = `${(100 * progress.fold / progress.folds).toFixed(0)}%`;
    }
    const losses = progress.losses ?? [];
    if (losses.length !== shownLosses) {
      const from = shownLosses / Math.max(1, losses.length), t0 = performance.now(), canvas = q('.aiv-loss');
      shownLosses = losses.length;
      cancelAnimationFrame(anim);
      const tick = (t) => {
        const k = reduce ? 1 : Math.min(1, (t - t0) / 900);
        drawLoss(canvas, losses, from + (1 - from) * (1 - Math.pow(1 - k, 3)));
        if (k < 1 && modal) anim = requestAnimationFrame(tick);
      };
      anim = requestAnimationFrame(tick);
    }
    if (!training) {
      q('#aiv-title').textContent = '학습 완료';
      q('.aiv-fold-t').textContent = progress.folds ? `정확도 시험 ${progress.folds}번 끝` : '실험이 3개 미만이라 정확도 시험은 건너뜀';
      q('.aiv-fold em').style.width = '100%';
      const res = q('.aiv-result');
      if (res.hidden) {
        res.hidden = false;
        q('.aiv-msg').textContent = progress.message ?? '';
        const target = progress.accuracy;
        const acc = q('.aiv-acc');
        if (target == null) { acc.textContent = '—'; return; }
        let v = 0; clearInterval(countTimer);
        countTimer = setInterval(() => {
          v = Math.min(target, v + Math.max(1, target / 40));
          acc.textContent = `${Math.round(v)}%`;
          if (v >= target) clearInterval(countTimer);
        }, reduce ? 0 : 25);
      }
    }
  }

  /* ── 교반 중 섞임 확률 그래프 ─────────────────────────────────────── */
  const live = { hist: [], batch: null };
  function pushLive(batchId, shape) {
    if (!shape) return;
    if (batchId !== live.batch) { live.batch = batchId; live.hist = []; }
    const last = live.hist[live.hist.length - 1];
    const now = Date.now();
    if (last && now - last.t < 700) return;
    live.hist.push({ t: now, p: shape.p, off: shape.off, restir: shape.restir, slope: shape.slope });
    if (live.hist.length > 400) live.hist.shift();
  }
  function drawLive(canvas, threshold) {
    if (!canvas) return;
    const hist = live.hist;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 320, h = canvas.clientHeight || 120;
    canvas.width = w * dpr; canvas.height = h * dpr;
    const g = canvas.getContext('2d'); g.scale(dpr, dpr); g.clearRect(0, 0, w, h);
    const x0 = 38, x1 = w - 40, y = (p) => 10 + (h - 26) * (1 - p);
    if (hist.length < 2) {
      g.fillStyle = css('--muted'); g.font = '12px system-ui'; g.fillText('AI 교반을 시작하면 섞임 확률이 그려져요', x0, h / 2); return;
    }
    const t0 = hist[0].t, t1 = hist[hist.length - 1].t, X = (t) => x0 + (x1 - x0) * (t - t0) / Math.max(1, t1 - t0);
    hist.forEach((s, i) => {          // 구간 배경: 꺼짐(회색), 다시 교반(주황)
      const n = hist[i + 1]; if (!n) return;
      if (s.off || s.restir) {
        g.fillStyle = s.off ? 'rgba(98,109,100,.13)' : 'rgba(184,75,35,.12)';
        g.fillRect(X(s.t), 4, X(n.t) - X(s.t), h - 20);
      }
    });
    g.setLineDash([5, 4]); g.strokeStyle = css('--orange'); g.lineWidth = 1.2;
    g.beginPath(); g.moveTo(x0, y(threshold)); g.lineTo(x1, y(threshold)); g.stroke(); g.setLineDash([]);
    g.fillStyle = css('--orange'); g.font = '11px system-ui'; g.fillText(`${Math.round(threshold * 100)}% 넘으면 멈춤`, x0 + 4, y(threshold) + 13);
    g.fillStyle = css('--muted'); g.font = '10px system-ui'; g.fillText('100%', 4, y(1) + 4); g.fillText('0%', 14, y(0) + 4);
    g.beginPath(); let started = false;
    hist.forEach((s) => {
      if (s.p == null) { started = false; return; }
      const px = X(s.t), py = y(s.p);
      if (!started) { g.moveTo(px, py); started = true; } else g.lineTo(px, py);
    });
    g.strokeStyle = css('--green'); g.lineWidth = 2.2; g.stroke();
    const last = [...hist].reverse().find((s) => s.p != null);
    if (last) {
      const px = X(last.t), py = y(last.p), r = 4 + (reduce ? 0 : 2 * Math.abs(Math.sin(Date.now() / 300)));
      g.beginPath(); g.arc(px, py, r, 0, Math.PI * 2); g.fillStyle = last.p >= threshold ? css('--orange') : css('--green'); g.fill();
      g.fillStyle = css('--ink'); g.font = '600 12px system-ui'; g.fillText(`${Math.round(last.p * 100)}%`, px + 8, py + 4);
    }
  }

  window.AIViz = { open, update, close, isOpen: () => Boolean(modal), pushLive, drawLive };
})();
