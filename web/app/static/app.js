/* 双 Debian 兼容性试跑平台前端（原生 JS，无外部依赖） */
'use strict';

const PROFILE_LABEL = { debian11: 'Debian 11', debian12: 'Debian 12' };
const STATUS_TEXT = {
  queued: '等待排队',
  claimed: '工作器已认领',
  running: 'GCC 编译/样例试跑中',
  succeeded: '该环境通过',
  failed: '该环境不通过',
};

let state = null;
let viewMode = 'live';          // 'live' | 'history'
let historyCache = new Map();   // rid -> round detail
let matrixSig = '';
let cardsKey = '';
let toastTimer = null;

const $ = (sel) => document.querySelector(sel);

function escapeHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function shortSha(sha) { return sha ? sha.slice(0, 12) : ''; }

function toast(msg, kind = 'info') {
  const el = $('#toast');
  el.textContent = msg;
  el.className = 'toast' + (kind === 'error' ? ' error' : kind === 'success' ? ' success' : '');
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
}

async function api(path, options) {
  const resp = await fetch(path, options);
  let body = null;
  try { body = await resp.json(); } catch (_) { /* 非 JSON */ }
  if (!resp.ok) {
    const detail = body && body.detail ? (typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail))
      : `HTTP ${resp.status}`;
    const err = new Error(detail);
    err.status = resp.status;
    err.body = body;
    throw err;
  }
  return body;
}

async function fetchState() {
  try {
    state = await api('/api/state');
    renderAll();
    setHealth(true);
  } catch (e) {
    setHealth(false, e.message);
  }
}

function setHealth(ok, msg) {
  const el = $('#api-health');
  if (ok) {
    el.className = 'pill pill-ok';
    el.innerHTML = `<span class="dot live"></span> 网页服务正常 · 已装载 ${state ? state.candidates.length : 0} 份内置源码`;
  } else {
    el.className = 'pill pill-bad';
    el.textContent = '无法连接网页 API：' + (msg || '');
  }
}

/* ---------------- 工作器状态 ---------------- */

function renderWorkers() {
  const box = $('#worker-chips');
  const workers = state ? state.workers : [];
  const byProfile = {};
  workers.forEach((w) => { byProfile[w.profile] = w; });
  let html = '';
  ['debian11', 'debian12'].forEach((p) => {
    const w = byProfile[p];
    if (!w) {
      html += `<span class="worker-chip"><span class="dot dead"></span><b>${PROFILE_LABEL[p]}</b><span class="wc-meta">工作器未连接</span></span>`;
      return;
    }
    const gcc = (w.gcc && w.gcc.version) ? w.gcc.version : (w.cc || 'gcc');
    const os = (w.os && w.os.pretty_name) || p;
    const cls = w.online ? 'live' : 'dead';
    const diskTxt = formatDiskBrief(w);
    html += `<span class="worker-chip ${w.paused ? 'chip-paused' : ''}" title="${escapeHtml(os)}｜已完成任务 ${w.jobs_done}｜最近心跳 ${w.last_seen_seconds}s 前｜${escapeHtml(diskTxt)}">
      <span class="dot ${cls}"></span>
      <b>${PROFILE_LABEL[p]}</b>
      <span class="wc-meta">${escapeHtml(gcc.split(')').pop().trim().slice(0, 42))}</span>
      <span class="wc-disk">${escapeHtml(diskTxt)}</span>
    </span>`;
  });
  box.innerHTML = html;
}

function fmtBytes(n) {
  if (n == null || !Number.isFinite(Number(n))) return '—';
  n = Number(n);
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

function formatDiskBrief(w) {
  const d = w.disk;
  if (!d) return '磁盘：未上报';
  if (!d.readable) return '磁盘：读不到 ⚠';
  return `可用 ${fmtBytes(d.free_bytes)} / ${fmtBytes(d.total_bytes)}`;
}

/* ---------------- 工作器磁盘面板 ---------------- */

let workerPanelSig = '';

function renderWorkerDiskPanel() {
  const grid = $('#worker-disk-grid');
  if (!state) return;
  const workers = state.workers || [];
  const sig = JSON.stringify(workers.map((w) => [
    w.worker_id, w.online, w.paused, w.accepting_jobs, w.min_free_bytes,
    w.disk && [w.disk.readable, w.disk.free_bytes, w.disk.total_bytes, w.disk.error],
    w.reclaim_running, w.reclaim_pending,
    w.last_reclaim && [w.last_reclaim.reclaim_id, w.last_reclaim.reclaimed_count,
      w.last_reclaim.kept_active_count, (w.last_reclaim.errors || []).length,
      w.last_reclaim.finished_at],
  ]));
  if (sig === workerPanelSig && grid.children.length) return;
  workerPanelSig = sig;

  if (!workers.length) {
    grid.innerHTML = '<div class="empty-state"><p>尚无工作器注册。Docker Compose 启动后两个 Debian 工作器会自动注册并上报磁盘余量。</p></div>';
    return;
  }
  grid.innerHTML = workers.map(renderWorkerDiskCard).join('');
}

function renderWorkerDiskCard(w) {
  const d = w.disk;
  const onlineCls = w.online ? '' : ' offline';
  const paused = !!w.paused;
  const statusCls = paused ? 'card-bad' : 'card-ok';
  const statusText = !w.online ? '离线（心跳超时）'
    : paused ? (w.pause_reason === 'disk-unreadable' ? '已暂停 · 磁盘读不到' : '已暂停 · 余量低于门槛')
    : '接单中 · 余量达标';
  const pct = d && d.readable && d.total_bytes > 0
    ? Math.min(100, Math.max(0, 100 - (d.free_bytes / d.total_bytes) * 100)) : 0;
  const barCls = paused ? 'bar-danger' : pct >= 85 ? 'bar-warn' : 'bar-ok';

  let diskBody;
  if (!d) {
    diskBody = '<div class="disk-unread">尚未收到磁盘上报，等待工作器心跳…</div>';
  } else if (!d.readable) {
    diskBody = `<div class="disk-unread">⚠ 余量读不到：${escapeHtml(d.error || 'statvfs 失败')}</div>`;
  } else {
    diskBody = `
      <div class="disk-meter">
        <div class="disk-bar"><div class="disk-bar-fill ${barCls}" style="width:${pct.toFixed(1)}%"></div></div>
        <div class="disk-nums">
          <span><b>可用</b> ${fmtBytes(d.free_bytes)}</span>
          <span><b>总量</b> ${fmtBytes(d.total_bytes)}</span>
          <span><b>已用</b> ${pct.toFixed(1)}%</span>
          ${d.free_override ? '<span class="tag tag-warn" title="演示环境注入的读数覆盖">注入读数</span>' : ''}
        </div>
      </div>`;
  }

  const thresholdMiB = Math.round((w.min_free_bytes || 0) / 1024 / 1024);
  const reclaim = w.last_reclaim;
  const reclaimBusy = w.reclaim_running || w.reclaim_pending;

  return `<article class="worker-disk-card ${statusCls}${onlineCls}" data-wid="${escapeHtml(w.worker_id)}">
    <div class="wd-head">
      <div>
        <h3>${escapeHtml(PROFILE_LABEL[w.profile] || w.profile)} <small>${escapeHtml(w.worker_id)}</small></h3>
        <div class="wd-os">${escapeHtml((w.os && w.os.pretty_name) || '')} · ${escapeHtml((w.gcc && w.gcc.version) || w.cc || '')}</div>
      </div>
      <span class="wd-status ${statusCls}"><span class="dot ${paused || !w.online ? 'dead' : 'live'}"></span>${escapeHtml(statusText)}</span>
    </div>
    ${diskBody}
    ${paused ? `<div class="pause-reason">⏸ 暂停原因：${escapeHtml(w.pause_reason_text || '余量不足或读不到')}
      <div class="hint">未认领的试跑保持排队，尝试次数不变；余量恢复后自动接单。</div></div>` : ''}
    <div class="wd-threshold">
      <label>最低余量门槛
        <input type="number" min="0" max="1048576" step="1" value="${thresholdMiB}"
          id="threshold-${escapeHtml(w.worker_id)}" title="单位 MiB；保存后随心跳/认领下发到该工作器" /> MiB
      </label>
      <button class="btn btn-ghost btn-small" data-action="set-threshold" data-wid="${escapeHtml(w.worker_id)}">保存门槛</button>
      <button class="btn btn-reclaim btn-small" data-action="request-reclaim" data-wid="${escapeHtml(w.worker_id)}"
        ${reclaimBusy ? 'disabled' : ''}>
        ${reclaimBusy ? '♻ 回收进行中…' : '♻ 发起回收'}
      </button>
    </div>
    ${w.active_job_ids && w.active_job_ids.length
      ? `<div class="wd-active">本机试跑中（回收时保留）：<code>${w.active_job_ids.map(escapeHtml).join('</code>, <code>')}</code></div>` : ''}
    ${renderReclaimBox(reclaim, reclaimBusy)}
  </article>`;
}

function renderReclaimBox(reclaim, busy) {
  if (!reclaim && !busy) {
    return '<div class="reclaim-box empty">暂无回收记录。试跑期间也可发起回收，仅清理本机已不用的试跑目录。</div>';
  }
  if (!reclaim) {
    return '<div class="reclaim-box">♻ 回收命令已下发，等待工作器回报…</div>';
  }
  const items = reclaim.items || [];
  const failed = items.filter((it) => it.action === 'failed');
  const kept = items.filter((it) => it.action === 'kept-active');
  const cleaned = items.filter((it) => it.action === 'reclaimed');
  const skipped = items.filter((it) => it.action === 'skipped');
  const beforeFree = reclaim.before && reclaim.before.readable ? fmtBytes(reclaim.before.free_bytes) : '—';
  const afterFree = reclaim.after && reclaim.after.readable ? fmtBytes(reclaim.after.free_bytes) : '—';
  const rows = items.map((it) => {
    const cls = it.action === 'reclaimed' ? 'rc-ok'
      : it.action === 'failed' ? 'rc-fail'
      : it.action === 'kept-active' ? 'rc-keep' : 'rc-skip';
    const label = { reclaimed: '已清理', 'kept-active': '保留(在用)', failed: '清理失败', skipped: '跳过' }[it.action] || it.action;
    return `<li class="${cls}"><code>${escapeHtml(it.name)}</code> <b>${label}</b>
      <span class="hint">${fmtBytes(it.bytes)} · ${escapeHtml(it.reason || '')}</span></li>`;
  }).join('');
  return `<div class="reclaim-box">
    <div class="reclaim-head">♻ 最近回收 <code>${escapeHtml(reclaim.reclaim_id || '')}</code>
      <span class="hint">${escapeHtml(reclaim.finished_at || '')} · 耗时 ${reclaim.duration_ms ?? '?'}ms · 原因 ${escapeHtml(reclaim.reason || '')}</span></div>
    <div class="reclaim-stats">
      <span>清理 <b>${reclaim.reclaimed_count ?? cleaned.length}</b> 个 / ${fmtBytes(reclaim.reclaimed_bytes)}</span>
      <span>保留在用 <b>${reclaim.kept_active_count ?? kept.length}</b> 个</span>
      <span>失败 <b class="${failed.length ? 'txt-danger' : ''}">${(reclaim.errors || []).length || failed.length}</b> 项</span>
      <span>可用余量 <b>${beforeFree} → ${afterFree}</b></span>
    </div>
    <details class="reclaim-details" ${failed.length || kept.length ? 'open' : ''}>
      <summary>逐项明细（清理 ${cleaned.length} / 保留 ${kept.length} / 失败 ${failed.length} / 跳过 ${skipped.length}）</summary>
      <ul class="reclaim-items">${rows || '<li class="hint">无候选目录</li>'}</ul>
      ${(reclaim.errors || []).length ? `<div class="reason-box"><b>未能清理/错误</b><ul>${
        reclaim.errors.map((e) => `<li>${escapeHtml(e)}</li>`).join('')}</ul></div>` : ''}
    </details>
  </div>`;
}

async function setThreshold(wid, btn) {
  const input = document.getElementById(`threshold-${wid}`);
  const mib = parseFloat(input ? input.value : '');
  if (!Number.isFinite(mib) || mib < 0) { toast('门槛需为 ≥0 的 MiB 数', 'error'); return; }
  const bytes = Math.round(mib * 1024 * 1024);
  btn.disabled = true;
  try {
    await api(`/api/workers/${encodeURIComponent(wid)}/disk-threshold`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ min_free_bytes: bytes }),
    });
    toast(`已保存 ${wid} 的最低余量门槛：${mib} MiB（${bytes} B），将随下次心跳/认领下发`, 'success');
    workerPanelSig = '';
    await fetchState();
  } catch (e) {
    toast('保存门槛失败：' + e.message, 'error');
  } finally {
    btn.disabled = false;
  }
}

async function requestReclaim(wid, btn) {
  btn.disabled = true;
  try {
    const data = await api(`/api/workers/${encodeURIComponent(wid)}/reclaim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: 'operator-reclaim' }),
    });
    toast(`已向 ${wid} 下发回收命令 ${data.command.reclaim_id}；工作器只清理本机已不用的试跑目录`, 'success');
    workerPanelSig = '';
    await fetchState();
  } catch (e) {
    toast('发起回收失败：' + e.message, 'error');
    btn.disabled = false;
  }
}

/* ---------------- 轮次选择 ---------------- */

function renderRoundSelect() {
  const sel = $('#round-select');
  const rounds = state ? state.rounds : [];
  const currentId = state ? state.current_round_id : null;
  const currentLabel = currentId ? `最新轮（实时）· ${currentId}` : '暂无轮次';
  let html = `<option value="__current__">${escapeHtml(currentLabel)}</option>`;
  rounds.forEach((r) => {
    const mark = r.status === 'done' ? '✔' : '⏳';
    const verdictTxt = Object.values(r.verdicts).map((v) =>
      v === 'compatible' ? '兼容' : v === 'incompatible' ? '不兼容' : '试跑中').join('/');
    html += `<option value="${escapeHtml(r.id)}">${mark} ${escapeHtml(r.id)} · ${r.candidate_ids.length} 候选 · ${escapeHtml(verdictTxt)}</option>`;
  });
  // 仅在选项内容变化时重建 DOM，避免轮询打断用户正在展开的下拉
  if (sel.dataset.sig !== html) {
    const prev = sel.value || '__current__';
    sel.innerHTML = html;
    sel.dataset.sig = html;
    // 保持选择；若之前选的历史轮仍存在则保留
    sel.value = (prev === '__current__' || rounds.some((r) => r.id === prev)) ? prev : '__current__';
  }
  if (viewMode === 'live') sel.value = '__current__';
}

$('#round-select').addEventListener('change', async (e) => {
  const v = e.target.value;
  matrixSig = '';
  if (v === '__current__') {
    viewMode = 'live';
    renderMatrix(state ? state.current_round : null);
  } else {
    viewMode = 'history';
    if (!historyCache.has(v)) {
      toast('加载历史轮次…');
      try {
        const data = await api(`/api/rounds/${encodeURIComponent(v)}`);
        historyCache.set(v, data.round);
      } catch (err) {
        toast('加载轮次失败：' + err.message, 'error');
        viewMode = 'live';
        $('#round-select').value = '__current__';
        return;
      }
    }
    renderMatrix(historyCache.get(v));
  }
});

/* ---------------- 候选卡片 ---------------- */

function renderCandidateCards() {
  const grid = $('#candidate-grid');
  if (!state) return;
  const key = state.candidates.map((c) => c.id + c.source_sha256).join('|');
  $('#candidate-count').textContent = `（${state.candidates.length} 份，均内置在交付仓库中）`;
  if (key === cardsKey && grid.children.length) return; // 保留用户输入的延迟值
  cardsKey = key;
  grid.innerHTML = state.candidates.map((c) => {
    const kindTag = c.kind
      ? `<span class="tag tag-${escapeHtml(c.kind)}">${escapeHtml(kindLabel(c.kind))}</span>`
      : '<span class="tag tag-other">内置源码</span>';
    const flags = c.compile.cflags.join(' ');
    return `
    <article class="candidate-card kind-${escapeHtml(c.kind || 'other')}">
      <div class="cc-head">
        <div>
          <h3 class="cc-name">${escapeHtml(c.name)}</h3>
          <div class="cc-version">${escapeHtml(c.id)} · v${escapeHtml(c.version)}</div>
        </div>
        ${kindTag}
      </div>
      <p class="cc-summary">${escapeHtml(c.summary)}</p>
      <div class="cc-meta">
        <span>样例 <b>${c.sample_count}</b> 条</span>
        <span>源码 <code>${c.source_bytes} B</code></span>
        <span>SHA256 <code>${shortSha(c.source_sha256)}</code></span>
      </div>
      <div class="cc-flags">编译：<code>${escapeHtml(c.compile.cc)} ${escapeHtml(flags)}</code></div>
      <div class="cc-actions">
        <div class="delay-row">
          <label class="delay-box">Debian11 延迟(秒)
            <input type="number" min="0" max="120" step="1" value="0"
              id="card-delay-${escapeHtml(c.id)}-debian11" title="单独调慢该候选在 Debian 11 工作器上的这一项试跑" />
          </label>
          <label class="delay-box">Debian12 延迟(秒)
            <input type="number" min="0" max="120" step="1" value="0"
              id="card-delay-${escapeHtml(c.id)}-debian12" title="单独调慢该候选在 Debian 12 工作器上的这一项试跑" />
          </label>
        </div>
        <div class="cc-buttons">
          <button class="btn btn-ghost btn-small" data-action="source" data-cid="${escapeHtml(c.id)}">查看源码</button>
          <button class="btn btn-run" data-action="run-one" data-cid="${escapeHtml(c.id)}">▶ 试跑此源码（双端）</button>
        </div>
      </div>
    </article>`;
  }).join('');
}

function kindLabel(kind) {
  return { stable: '稳定候选', 'portability-trap': '新特性·跨版本差异', 'logic-bug': '含边界缺陷' }[kind] || '内置候选';
}

/* ---------------- 发起轮次 ---------------- */

function collectDelays(cids) {
  const delays = {};
  cids.forEach((cid) => {
    const get = (p) => {
      const el = document.getElementById(`card-delay-${cid}-${p}`);
      let v = parseFloat(el ? el.value : '0');
      if (!Number.isFinite(v) || v < 0) v = 0;
      return Math.min(120, v);
    };
    delays[cid] = { debian11: get('debian11'), debian12: get('debian12') };
  });
  return delays;
}

async function launchRound(cids, btn) {
  const delays = collectDelays(cids);
  const slowed = Object.entries(delays).flatMap(([cid, d]) =>
    ['debian11', 'debian12'].filter((p) => d[p] > 0).map((p) => `${cid}/${PROFILE_LABEL[p]} +${d[p]}s`));
  if (btn) btn.disabled = true;
  try {
    const data = await api('/api/rounds', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ candidate_ids: cids, delays }),
    });
    viewMode = 'live';
    $('#round-select').value = '__current__';
    matrixSig = '';
    toast(`轮次 ${data.round.id} 已创建：${cids.length} 份候选 × 2 环境 = ${data.round.counts.jobs_total} 项试跑${slowed.length ? '；慢项：' + slowed.join('，') : ''}`, 'success');
    await fetchState();
  } catch (e) {
    toast('创建轮次失败：' + e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

$('#btn-run-all').addEventListener('click', (e) => {
  if (!state || !state.candidates.length) { toast('候选目录尚未装载', 'error'); return; }
  launchRound(state.candidates.map((c) => c.id), e.currentTarget);
});

document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-action]');
  if (!btn) return;
  const action = btn.dataset.action;
  const cid = btn.dataset.cid;
  const wid = btn.dataset.wid;
  if (action === 'run-one') launchRound([cid], btn);
  else if (action === 'source') openSource(cid);
  else if (action === 'apply-delay') applyJobDelay(btn.dataset.jid, btn);
  else if (action === 'set-threshold') setThreshold(wid, btn);
  else if (action === 'request-reclaim') requestReclaim(wid, btn);
});

async function applyJobDelay(jid, btn) {
  const input = document.getElementById(`delay-input-${jid}`);
  const v = parseFloat(input ? input.value : '0');
  if (!Number.isFinite(v) || v < 0 || v > 120) { toast('延迟需为 0–120 秒', 'error'); return; }
  btn.disabled = true;
  try {
    await api(`/api/jobs/${encodeURIComponent(jid)}/delay`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ delay_seconds: v }),
    });
    toast(`已把任务 ${jid.slice(-6)} 的延迟调整为 ${v}s（排队中的任务生效）`, 'success');
    await fetchState();
  } catch (e) {
    toast('调整延迟失败：' + e.message, 'error');
  } finally {
    btn.disabled = false;
  }
}

/* ---------------- 源码弹窗 ---------------- */

async function openSource(cid) {
  const modal = $('#source-modal');
  $('#source-modal-title').textContent = '候选源码加载中…';
  $('#source-modal-body').textContent = '加载中…';
  $('#source-modal-sha').textContent = '';
  modal.hidden = false;
  try {
    const data = await api(`/api/candidates/${encodeURIComponent(cid)}/source`);
    $('#source-modal-title').textContent = `${data.name} · ${data.source_file}`;
    $('#source-modal-sha').textContent = 'SHA256 ' + data.source_sha256;
    $('#source-modal-body').textContent = data.source_code;
  } catch (e) {
    $('#source-modal-body').textContent = '加载失败：' + e.message;
  }
}
function closeSource() { $('#source-modal').hidden = true; }
$('#source-modal-close').addEventListener('click', closeSource);
$('#source-modal').addEventListener('click', (e) => { if (e.target.id === 'source-modal') closeSource(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeSource(); });

/* ---------------- 矩阵渲染 ---------------- */

function renderRoundBadge(round) {
  const badge = $('#round-badge');
  const hint = $('#round-hint');
  if (!round) {
    badge.textContent = '暂无轮次';
    hint.textContent = '每次试跑都会生成独立新轮次；旧轮结果不会为新轮放行。';
    return;
  }
  badge.textContent = `${round.id} · ${round.status === 'done' ? '已结束' : '进行中'} · ${round.counts.terminal}/${round.counts.jobs_total} 项终态`;
  hint.textContent = viewMode === 'history'
    ? '正在查看历史轮次：其下载门禁只依据该轮自身结果。'
    : '下载按钮只在本轮该候选双端均通过时点亮；其它候选仍在试跑不影响它下载。';
}

function renderMatrix(round) {
  const empty = $('#matrix-empty');
  const wrap = $('#matrix-wrap');
  renderRoundBadge(round);
  if (!round) {
    empty.hidden = false;
    wrap.hidden = true;
    matrixSig = '';
    return;
  }
  empty.hidden = true;
  wrap.hidden = false;

  const sig = round.id + '|' + round.candidate_ids.join(',') + '|'
    + round.jobs.map((j) => `${j.id}:${j.status}:${j.result ? (j.result.ok ? 'P' : 'F') + JSON.stringify(j.result.counts || {}) : '-'}:${j.delay_seconds}`).join(';')
    + '|' + Object.values(round.verdicts).map((v) => v.state).join(',');
  if (sig === matrixSig) return; // 状态无变化，保留 DOM（含正在输入的延迟框）
  matrixSig = sig;

  const body = $('#matrix-body');
  body.innerHTML = round.candidate_ids.map((cid) => {
    const cand = state.candidates.find((c) => c.id === cid) || { name: cid, version: '' };
    const verdict = round.verdicts[cid] || { state: 'running', reasons: [], downloadable: false };
    const jobs = round.jobs.filter((j) => j.candidate_id === cid);
    const cell11 = jobs.find((j) => j.profile === 'debian11');
    const cell12 = jobs.find((j) => j.profile === 'debian12');
    return `<tr>
      <td class="cand-cell">
        <div class="cand-name">${escapeHtml(cand.name)}</div>
        <div class="cand-sha">${escapeHtml(cid)} · ${shortSha(round.jobs.find((j) => j.candidate_id === cid)?.source_sha256)}</div>
        ${renderVerdictBox(round.id, cid, verdict)}
      </td>
      <td>${cell11 ? renderTrialCell(cell11) : '<div class="trial-cell"><span class="chip chip-queued">任务缺失</span></div>'}</td>
      <td>${cell12 ? renderTrialCell(cell12) : '<div class="trial-cell"><span class="chip chip-queued">任务缺失</span></div>'}</td>
    </tr>`;
  }).join('');
}

function renderVerdictBox(rid, cid, v) {
  if (v.state === 'compatible') {
    return `<div class="verdict-box compatible">
      <div class="verdict-title">✓ 同一候选双端均通过 · 判定兼容</div>
      <div class="verdict-actions">
        <a class="btn btn-download btn-small" href="/api/rounds/${encodeURIComponent(rid)}/candidates/${encodeURIComponent(cid)}/download" download>
          ⬇ 下载验证通过源码包 (.tar.gz)
        </a>
      </div>
      <div class="hint" style="margin-top:6px">包内含 C 源码、样例、Makefile、自测脚本与 VERIFIED.txt 双端记录。</div>
    </div>`;
  }
  if (v.state === 'incompatible') {
    const reasons = (v.reasons || []).slice(0, 6).map((r) => `<li>${escapeHtml(stripProfile(r))}</li>`).join('');
    return `<div class="verdict-box incompatible">
      <div class="verdict-title">✗ 任一侧失败 · 判定不兼容，下载锁定</div>
      <ul class="verdict-reasons">${reasons || '<li>存在未通过项</li>'}</ul>
      <div class="verdict-actions">
        <button class="btn btn-download btn-small" aria-disabled="true" disabled title="本轮双端未全部通过，不能下载">🔒 下载已锁定</button>
      </div>
    </div>`;
  }
  return `<div class="verdict-box running">
    <div class="verdict-title">⏳ 本轮双端试跑进行中…</div>
    <div class="hint" style="margin-top:4px">两侧都完成且都通过后才会解锁下载；其它候选的试跑与下载不受此项影响。</div>
  </div>`;
}

function stripProfile(msg) {
  return String(msg || '').replace(/^\[[^\]]*\]\s*/, '');
}

function statusChip(job) {
  const map = {
    queued: 'chip-queued', claimed: 'chip-running', running: 'chip-running',
    succeeded: 'chip-succeeded', failed: 'chip-failed',
  };
  const cls = map[job.status] || 'chip-queued';
  return `<span class="chip ${cls}">${escapeHtml(STATUS_TEXT[job.status] || job.status)}</span>`;
}

function renderTrialCell(job) {
  const res = job.result;
  let meta = '';
  if (res) {
    const gccVer = res.gcc && res.gcc.version ? res.gcc.version : '';
    const counts = res.counts || {};
    const dur = res.duration_ms ? (res.duration_ms / 1000).toFixed(2) + 's' : '';
    meta = `<span class="trial-meta" title="${escapeHtml(gccVer)}">样例 ${counts.passed ?? 0}/${counts.total ?? 0} 通过${counts.failed ? ` · 失败 ${counts.failed}` : ''}${counts.skipped ? ` · 未执行 ${counts.skipped}` : ''} · ${dur}</span>`;
  } else if (job.claimed_by) {
    meta = `<span class="trial-meta">工作器 ${escapeHtml(job.claimed_by)}</span>`;
  }
  const delayTag = job.delay_seconds > 0
    ? `<span class="trial-delay-tag" title="${escapeHtml(res && res.delay_note ? res.delay_note : '')}">🐢 延迟 +${job.delay_seconds}s</span>` : '';

  let delayEditor = '';
  if (job.status === 'queued') {
    delayEditor = `<div class="delay-edit">
      <label>单独调慢此项：
        <input type="number" min="0" max="120" step="1" value="${job.delay_seconds || 0}" id="delay-input-${job.id}" /> 秒
      </label>
      <button class="btn btn-ghost btn-tiny" data-action="apply-delay" data-jid="${escapeHtml(job.id)}">应用</button>
    </div>`;
  }

  let reasonsBox = '';
  if (res && Array.isArray(res.failure_reasons) && res.failure_reasons.length) {
    reasonsBox = `<div class="reason-box"><b>失败原因</b><ul>${
      res.failure_reasons.map((r) => `<li>${escapeHtml(stripProfile(r))}</li>`).join('')
    }</ul></div>`;
  }

  let details = '';
  if (res) details = renderLogs(job, res);

  return `<div class="trial-cell">
    <div class="trial-top">${statusChip(job)}${delayTag}${meta}</div>
    ${delayEditor}
    ${reasonsBox}
    ${details}
  </div>`;
}

function renderLogs(job, res) {
  const comp = res.compile || {};
  const gcc = res.gcc && res.gcc.version ? res.gcc.version : '';
  const compileLog = (comp.stderr || '') + (comp.stdout ? (comp.stderr ? '\n--- stdout ---\n' : '') + comp.stdout : '');
  const compileOk = comp.ok;
  const argv = Array.isArray(comp.argv) ? comp.argv.map((a) => {
    // 缩短工作目录前缀，便于阅读
    return a.replace(/^\/tmp\/gsb-runs\//, '…/');
  }).join(' ') : '';
  const samples = (res.samples || []).map(renderSample).join('');
  return `<details class="log-details" ${job.status === 'failed' ? 'open' : ''}>
    <summary>编译与样例明细（${escapeHtml(gcc.split(')').pop().trim().slice(0, 40) || 'GCC')}）</summary>
    <div class="log-body">
      <div class="log-block">
        <div class="log-block-title">编译命令 / 结果（rc=${comp.rc ?? '?'}，${comp.duration_ms ?? '?'}ms）</div>
        <pre class="log">${escapeHtml('$ ' + argv)}</pre>
        <pre class="log ${compileOk ? '' : 'err'}">${escapeHtml(compileLog || (compileOk ? '(编译无输出，成功)' : '(无编译输出)'))}</pre>
      </div>
      <div class="log-block">
        <div class="log-block-title">巡检样例（${(res.counts || {}).passed ?? 0}/${(res.counts || {}).total ?? 0} 通过）</div>
        <div class="sample-list">${samples || '<div class="hint">无样例记录</div>'}</div>
      </div>
    </div>
  </details>`;
}

function renderSample(s) {
  const cls = s.skipped ? 'skip' : (s.passed ? 'pass' : 'fail');
  const icon = s.skipped ? '⏭' : (s.passed ? '✓' : '✗');
  const reasons = (s.reasons || []).map((r) => `<li>${escapeHtml(r)}</li>`).join('');
  const hasOut = (s.stdout && s.stdout.trim()) || (s.stderr && s.stderr.trim());
  const outBlock = hasOut ? `<details><summary>查看程序输出</summary>
    ${s.stdout ? `<div class="log-block-title">stdout</div><pre class="log">${escapeHtml(s.stdout)}</pre>` : ''}
    ${s.stderr ? `<div class="log-block-title">stderr</div><pre class="log err">${escapeHtml(s.stderr)}</pre>` : ''}
  </details>` : '';
  return `<div class="sample-item ${cls}">
    <div class="sample-head">
      <span class="sample-icon">${icon}</span>
      <span class="sample-id">${escapeHtml(s.id)}</span>
      <span class="sample-name">${escapeHtml(s.name)}</span>
      <span class="sample-dur">rc=${s.actual_rc == null ? '—' : s.actual_rc} · ${s.duration_ms ?? 0}ms</span>
    </div>
    ${reasons ? `<ul class="sample-reasons">${reasons}</ul>` : ''}
    ${outBlock}
  </div>`;
}

/* ---------------- 总渲染与轮询 ---------------- */

function renderAll() {
  if (!state) return;
  renderWorkers();
  renderWorkerDiskPanel();
  renderRoundSelect();
  renderCandidateCards();
  if (viewMode === 'live') {
    renderMatrix(state.current_round);
  } else {
    renderMatrix(historyCache.get($('#round-select').value) || null);
  }
}

fetchState();
setInterval(fetchState, 2000);
