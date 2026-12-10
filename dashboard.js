'use strict';

const byId = id => document.getElementById(id);
const ACTIVE = new Set(['queued', 'running']);
const labels = {
  unsampled: '待采样', queued: '排队中', running: '诊断中', healthy: '正常', alert: '告警',
  pending: '待审批', approved: '已批准', rejected: '已驳回', insufficient: '证据不足',
  failed: '诊断失败', interrupted: '已中断', unavailable: '不可用',
  observed: '活动告警', resolved: '已恢复', stale: '心跳过期', degraded: '收到异常'
};
const scenarioNames = new Map();
const decisionButtons = [...document.querySelectorAll('[data-decision]')];
let currentRun = null;
let activeStream = null;
let viewVersion = 0;
let historyVersion = 0;
let historyCursor = null;
let submitting = false;
let starting = false;
let nodeVersion = 0;
let nodeSignature = '';
let mqttSignature = '';

function element(tag, text, className = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path, body) {
  const headers = {};
  const settings = { headers, signal: AbortSignal.timeout(12000) };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    const token = byId('write-token').value.trim();
    if (token) headers.Authorization = 'Bearer ' + token;
    settings.method = 'POST';
    settings.body = JSON.stringify(body);
  }
  const response = await fetch(path, settings);
  if (!response.headers.get('Content-Type')?.includes('application/json')) {
    throw new Error(`服务返回 HTTP ${response.status}`);
  }
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
  return payload;
}

function feedback(message) {
  byId('message').textContent = message;
}

function formatTime(value) {
  return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—';
}

function renderNodes(items) {
  const select = byId('node-select');
  if (!select.options.length) {
    select.replaceChildren(...items.map(node => new Option(node.id, node.id)));
  }
  const signature = items.map(node => [node.id, node.run_id, node.state].join(':')).join('|');
  if (signature === nodeSignature) return;
  nodeSignature = signature;
  byId('nodes').replaceChildren(...items.map(node => {
    const button = element('button', '', 'node');
    button.type = 'button';
    button.dataset.node = node.id;
    button.setAttribute('aria-pressed', String(node.id === select.value));
    const state = element('small', labels[node.state] || node.state);
    state.dataset.state = node.state;
    button.append(element('strong', node.id), state);
    button.addEventListener('click', () => {
      select.value = node.id;
      syncSelectedNode();
      if (node.run_id) openRun(node.run_id);
    });
    return button;
  }));
}

function syncSelectedNode() {
  const selected = byId('node-select').value;
  document.querySelectorAll('[data-node]').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.node === selected));
  });
}

async function refreshNodes() {
  const version = ++nodeVersion;
  const { items } = await api('api/nodes');
  if (version === nodeVersion) renderNodes(items);
}

function trend(canvas, values) {
  const width = Math.max(canvas.clientWidth, 1);
  const height = Math.max(canvas.clientHeight, 1);
  const scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  const context = canvas.getContext('2d');
  if (!context) return;
  context.scale(scale, scale);
  context.lineWidth = 1.5;
  context.strokeStyle = '#a7efc7';
  context.beginPath();
  let drawing = false;
  values.forEach((value, index) => {
    if (!Number.isFinite(value)) {
      drawing = false;
      return;
    }
    const x = 1 + index / Math.max(values.length - 1, 1) * (width - 2);
    const y = height - 2 - value / 100 * (height - 4);
    if (drawing) context.lineTo(x, y);
    else context.moveTo(x, y);
    drawing = true;
  });
  context.stroke();
}

async function refreshHost() {
  const status = byId('service-health');
  try {
    const snapshot = await api('api/telemetry/host');
    const last = snapshot.samples.at(-1);
    byId('host-source').textContent = `${snapshot.platform} · 服务运行环境 · ${formatTime(last?.at)}`;
    for (const key of ['cpu', 'memory', 'disk']) {
      const values = snapshot.samples.map(sample => sample[key + '_pct']);
      const current = values.at(-1);
      byId(key + '-value').textContent = Number.isFinite(current) ? current.toFixed(1) + '%' : '—';
      trend(byId(key + '-trend'), values);
    }
    const alerts = byId('host-alerts');
    const existingIds = [...alerts.querySelectorAll('[data-run-id]')].map(button => button.dataset.runId);
    const open = snapshot.open_alerts || [];
    if (existingIds.join(',') !== open.map(alert => alert.run_id).join(',')) {
      alerts.replaceChildren(...open.map(alert => {
        const button = element('button', alert.title);
        button.type = 'button';
        button.dataset.state = 'alert';
        button.dataset.runId = alert.run_id;
        button.addEventListener('click', () => openRun(alert.run_id));
        return button;
      }));
    }
    status.textContent = last?.errors.length ? '采样部分不可用' : '在线';
    status.dataset.state = last?.errors.length ? 'alert' : 'ready';
  } catch {
    status.textContent = '遥测暂不可用';
    status.dataset.state = 'alert';
  }
}

async function refreshMqtt() {
  try {
    const snapshot = await api('api/telemetry/mqtt');
    if (!snapshot.enabled) return;
    byId('mqtt').hidden = false;
    const state = { subscribed: '已订阅', connecting: '连接中', unavailable: '暂不可用' };
    byId('mqtt-state').textContent = `${state[snapshot.state] || snapshot.state} · ${snapshot.prefix} · 忽略无效消息 ${snapshot.ignored} 条`;
    const signature = JSON.stringify(snapshot.nodes);
    if (signature === mqttSignature) return;
    mqttSignature = signature;
    byId('mqtt-nodes').replaceChildren(...snapshot.nodes.map(node => {
      const item = element(node.run_id ? 'button' : 'div', '', 'node mqtt-node');
      const status = element('small', labels[node.state] || node.state);
      status.dataset.state = node.state;
      item.append(element('strong', node.id), status);
      if (node.last_code) item.append(element('small', node.last_code));
      if (node.last_at) item.append(element('small', formatTime(node.last_at)));
      if (node.run_id) {
        item.type = 'button';
        item.addEventListener('click', () => openRun(node.run_id));
      }
      return item;
    }));
  } catch {
    byId('mqtt-state').textContent = 'MQTT 遥测暂不可用';
  }
}

function citationButtons(ids) {
  return ids.map(id => {
    const button = element('button', id);
    button.type = 'button';
    button.addEventListener('click', () => {
      const target = byId('evidence-' + id) || byId('candidate-' + id);
      if (!target) return;
      target.open = true;
      target.querySelector('summary').focus();
    });
    return button;
  });
}

function knowledgeDetails(item, open = false) {
  const details = document.createElement('details');
  details.open = open;
  details.append(element('summary', `${item.id} v${item.version} · ${item.title}`),
                 element('p', '来源 · ' + item.source));
  if (item.matched_features) details.append(element('p', '匹配特征 · ' + item.matched_features.join('、')));
  const steps = document.createElement('ol');
  steps.append(...item.check_steps.map(step => element('li', step)));
  details.append(element('p', '核查步骤'), steps,
                 element('p', '恢复判据 · ' + item.recovery_criteria.join('；')));
  return details;
}

function renderTriage(run) {
  const panel = byId('triage-result');
  panel.hidden = !run.triage_mode;
  panel.replaceChildren();
  if (!run.triage_mode) return;
  const modes = { exact: '精确命中', similar: '相似参考', fallback: '待补充证据' };
  panel.append(element('h4', modes[run.triage_mode]));
  if (run.kb_hits.length && run.triage_mode === 'fallback') {
    panel.append(element('p', '以下候选未达到匹配门槛。'));
  }
  panel.append(...run.kb_hits.map(item => {
    const details = knowledgeDetails(item, run.triage_mode === 'exact');
    details.id = 'candidate-' + item.id;
    return details;
  }));
  if (run.missing_evidence.length) {
    panel.append(element('p', '待补证据 · ' + run.missing_evidence.join('、')));
  }
  if (run.confirmed_facts?.length) {
    const facts = element('section', '', 'triage-facts');
    const list = document.createElement('ul');
    list.append(...run.confirmed_facts.map(fact => element('li', fact)));
    facts.append(element('h4', '已确认事实'), list);
    panel.append(facts);
  }
  if (run.hypotheses?.length) {
    const hypotheses = element('section', '', 'triage-hypotheses');
    const list = document.createElement('ul');
    list.append(...run.hypotheses.map(item => element('li',
      `待验证 · ${item.kb_id === 'novel' ? '新假设' : item.kb_id} · ${item.statement} 核查：${item.verify_step}`)));
    hypotheses.append(element('h4', '待验证假设'), list);
    panel.append(hypotheses);
  }
  if (run.next_readonly_check) {
    const citations = element('div', '', 'citation-list');
    citations.append(...citationButtons(run.triage_citations));
    panel.append(element('p', '下一步只读核查 · ' + run.next_readonly_check), citations);
  }
  const fallback = {
    invalid_citations: '模型引用未通过核验。已保留观测证据。',
    invalid_output: '模型输出未通过事实或只读约束。已保留观测证据。',
    unavailable: '模型暂不可用。已保留观测证据。',
    rate_limited: '模型调用已达限额。已保留观测证据。'
  };
  if (fallback[run.model_result]) panel.append(element('p', fallback[run.model_result]));
}

function renderRun(run) {
  const changing = currentRun?.id !== run.id;
  currentRun = run;
  byId('workspace').hidden = false;
  const download = byId('report-download');
  download.href = 'api/runs/' + run.id;
  download.download = 'edgepulse-' + run.id + '.json';
  byId('report-title').textContent = run.report.title;
  byId('report-detail').textContent = run.report.detail;
  renderTriage(run);
  const notes = [run.id, formatTime(run.created_at), run.node, labels[run.status]];
  if (run.latency_ms !== null) notes.push(`诊断 ${run.latency_ms} ms`, `${run.tokens} Token`);
  byId('run-id').textContent = notes.join(' · ');
  const hostRun = run.source === 'runtime-host';
  const mqttRun = run.source === 'mqtt';
  byId('chart-title').textContent = hostRun ? run.metric_label + '实测指标'
    : (run.industrial_simulation ? '模拟继电器采样' : (mqttRun ? '已接收的异常心跳' : '连续异常心跳'));
  byId('threshold').textContent = hostRun
    ? `告警水位 ${run.threshold}% · 恢复水位低于 ${run.recovery_threshold}%`
    : `阈值 ${run.threshold} 次 · ${mqttRun ? 'MQTT 订阅' : (run.samples.length ? (run.alert ? '注入时触发告警' : '未触发告警') : '等待采样')}`;
  byId('chart').replaceChildren(...run.samples.map((sample, index) => {
    const column = element('div', '', 'sample');
    const value = hostRun ? sample.value : sample.streak;
    column.title = sample.at ? formatTime(sample.at) : sample.message;
    const bar = element('span', '', value >= run.threshold ? 'bar alert' : 'bar');
    bar.style.setProperty('--height', `${8 + (hostRun ? value * .65 : value * 20)}px`);
    bar.setAttribute('aria-hidden', 'true');
    column.append(element('strong', hostRun ? value.toFixed(1) + '%' : String(value)), bar,
                  element('span', hostRun ? `采样 ${index + 1}` : `第 ${sample.tick} 次 · ${sample.code}`));
    return column;
  }));
  byId('node-state').textContent = hostRun || mqttRun
    ? labels[run.status] : (ACTIVE.has(run.status)
      ? labels[run.status] : `本次演练状态 · ${labels[run.simulation_state] || run.simulation_state}`);
  byId('evidence').replaceChildren(...run.evidence.map(item => {
    const details = document.createElement('details');
    details.id = 'evidence-' + item.id;
    details.append(element('summary', `${item.id} · ${item.title}`), element('pre', item.text));
    return details;
  }));
  if (!run.evidence.length) byId('evidence').textContent = '暂无诊断证据。';
  byId('citations').replaceChildren(...citationButtons(run.report.citations));
  const model = run.model_suggestion;
  byId('model-summary').hidden = Boolean(run.triage_mode) || (!model && !run.model_result);
  byId('model-detail').textContent = model?.summary || (run.model_result === 'invalid_citations'
    ? '模型引用未通过校验，已保留规则报告。' : '模型暂不可用，已保留规则报告。');
  const check = byId('model-check');
  check.hidden = !model?.next_check;
  check.textContent = model?.next_check || '';
  byId('model-citations').replaceChildren(...citationButtons(model?.citations || []));
  if (changing) {
    byId('approval-note').value = '';
    byId('reviewed-evidence').checked = false;
  }
  byId('industrial-review').hidden = !run.industrial_simulation;
  byId('approval').hidden = run.status !== 'pending';
  const audit = run.approval;
  byId('decision').textContent = audit
    ? [labels[run.status], audit.actor, formatTime(audit.at), audit.note].filter(Boolean).join(' · ')
    : (run.decision ? labels[run.status] : '');
}

function followTrace(runId, version) {
  const stream = new EventSource(`api/runs/${runId}/stream`);
  activeStream = stream;
  const displayed = new Set();
  stream.addEventListener('step', event => {
    if (version !== viewVersion) return;
    if (event.lastEventId && displayed.has(event.lastEventId)) return;
    if (event.lastEventId) displayed.add(event.lastEventId);
    const step = JSON.parse(event.data);
    const time = step.elapsed_ms === null ? '' : ` · ${step.elapsed_ms} ms`;
    byId('trace').append(element('li', `${step.stage} · ${step.detail}${time}`));
  });
  stream.addEventListener('done', async () => {
    stream.close();
    if (version !== viewVersion) return;
    try {
      const run = await api(`api/runs/${runId}`);
      if (version !== viewVersion) return;
      renderRun(run);
      feedback('诊断记录已更新。');
      await Promise.all([refreshNodes(), loadHistory()]);
    } catch (error) {
      if (version === viewVersion) feedback(error.message);
    }
  });
  stream.addEventListener('error', () => {
    if (version !== viewVersion) return;
    feedback(stream.readyState === EventSource.CLOSED ? '轨迹连接已关闭，可点击重播。' : '轨迹连接中断，正在重连。');
  });
}

async function openRun(runId, updateUrl = true) {
  const version = ++viewVersion;
  activeStream?.close();
  byId('approval').hidden = true;
  feedback('正在读取诊断记录…');
  try {
    const run = await api(`api/runs/${runId}`);
    if (version !== viewVersion) return;
    if (updateUrl) history.replaceState(null, '', '#' + runId);
    renderRun(run);
    byId('trace').replaceChildren();
    followTrace(runId, version);
  } catch (error) {
    if (version === viewVersion) feedback(error.message);
  }
}

async function loadHistory(append = false) {
  const version = ++historyVersion;
  const more = byId('history-more');
  more.disabled = true;
  const filter = byId('history-filter').value;
  const query = new URLSearchParams({ limit: '12' });
  if (filter) query.set('status', filter);
  if (append && historyCursor) query.set('before', historyCursor);
  try {
    const page = await api('api/runs?' + query);
    if (version !== historyVersion) return;
    historyCursor = page.next_before;
    const items = byId('history-items');
    if (!append) items.replaceChildren();
    if (!page.items.length && !append) items.textContent = '暂无符合筛选条件的记录。';
    for (const item of page.items) {
      const row = element('div', '', 'history-row');
      const link = element('button', item.title);
      link.type = 'button';
      link.addEventListener('click', async () => {
        await openRun(item.id);
        const workspace = byId('workspace');
        if (!workspace.hidden) workspace.scrollIntoView({ block: 'start' });
      });
      const status = element('span', labels[item.status] || item.status);
      status.dataset.state = item.status;
      const source = { 'runtime-host': '运行环境', mqtt: 'MQTT 订阅' };
      const context = source[item.source] || scenarioNames.get(item.scenario) || item.scenario;
      row.append(link, status, element('small',
        `${formatTime(item.created_at)} · ${item.node} · ${context}`));
      items.append(row);
    }
    more.hidden = !historyCursor;
  } catch (error) {
    if (version === historyVersion) byId('history-items').textContent = error.message;
  } finally {
    if (version === historyVersion) more.disabled = false;
  }
}

let runbookSearchVersion = 0;

async function searchRunbooks() {
  const version = ++runbookSearchVersion;
  const results = byId('runbook-results');
  const query = encodeURIComponent(byId('runbook-query').value);
  const scope = byId('runbook-scope').value;
  try {
    const data = await api('api/' + scope + '?q=' + query);
    if (version !== runbookSearchVersion) return;
    results.replaceChildren(...data.items.map(item => {
      if (scope === 'knowledge') return knowledgeDetails(item);
      const details = document.createElement('details');
      details.append(element('summary', `${item.id} · ${item.title}`), element('p', item.text));
      return details;
    }));
    if (!data.items.length) results.textContent = '没有匹配的手册。';
  } catch (error) {
    if (version === runbookSearchVersion) results.textContent = error.message;
  }
}

async function loadEvaluation() {
  try {
    const { latest } = await api('api/evaluation');
    if (!latest) return;
    byId('evaluation-date').textContent = formatTime(latest.created_at);
    byId('evaluation-summary').textContent =
      `${latest.pass_count}/${latest.case_count} 通过 · 拒答 ${latest.correct_refusals}/${latest.refusal_cases} · 引用 ${latest.correct_citations}/${latest.citation_cases} · P95 ${latest.p95_ms} ms · ${latest.tokens} Token`;
    const cases = byId('evaluation-cases');
    const details = document.createElement('details');
    const list = document.createElement('ol');
    list.append(...latest.cases.map(item => element('li',
      `${item.passed ? '通过' : '失败'} · ${item.name} · ${item.latency_ms} ms`)));
    details.append(element('summary', '查看逐题结果'), list);
    cases.replaceChildren(details);
  } catch (error) {
    byId('evaluation-summary').textContent = error.message;
  }
}

byId('inject-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (starting) return;
  starting = true;
  byId('inject').disabled = true;
  feedback('正在提交演练…');
  try {
    const { id } = await api('api/runs', {
      node: byId('node-select').value, scenario: byId('scenario-select').value,
      use_model: byId('use-model').checked,
      triage_version: 2
    });
    await openRun(id);
  } catch (error) {
    feedback(error.message);
  } finally {
    byId('inject').disabled = false;
    starting = false;
  }
});

decisionButtons.forEach(button => button.addEventListener('click', async () => {
  if (!currentRun || submitting) return;
  const reviewed = currentRun.industrial_simulation && byId('reviewed-evidence').checked;
  if (currentRun.industrial_simulation && button.dataset.decision === 'approve' && !reviewed) {
    feedback('请先核验本轮指标、日志与上下文。');
    return;
  }
  const runId = currentRun.id;
  const version = viewVersion;
  submitting = true;
  feedback('正在保存审批结果…');
  decisionButtons.forEach(item => { item.disabled = true; });
  try {
    await api(`api/runs/${runId}/decision`, {
      decision: button.dataset.decision, note: byId('approval-note').value,
      reviewed_evidence: reviewed ? ['MET-01', 'LOG-01', 'CTX-01'] : undefined
    });
    if (version === viewVersion) await openRun(runId);
    else await Promise.all([refreshNodes(), loadHistory()]);
  } catch (error) {
    feedback(error.message);
  } finally {
    decisionButtons.forEach(item => { item.disabled = false; });
    submitting = false;
  }
}));

byId('replay').addEventListener('click', () => { if (currentRun) openRun(currentRun.id); });
byId('node-select').addEventListener('change', syncSelectedNode);
byId('scenario-select').addEventListener('change', () => {
  const skipModel = byId('scenario-select').value === 'healthy';
  byId('use-model').disabled = skipModel;
  if (skipModel) byId('use-model').checked = false;
});
byId('history-filter').addEventListener('change', () => loadHistory());
byId('history-more').addEventListener('click', () => loadHistory(true));
byId('runbook-scope').addEventListener('change', searchRunbooks);
byId('runbook-form').addEventListener('submit', event => {
  event.preventDefault();
  searchRunbooks();
});

async function initialize() {
  refreshHost();
  setInterval(() => { if (!document.hidden) refreshHost(); }, 4000);
  try {
    const configuration = await api('api/scenarios');
    for (const scenario of configuration.items) scenarioNames.set(scenario.id, scenario.label);
    byId('scenario-select').replaceChildren(...configuration.items.map(item => new Option(item.label, item.id)));
    byId('model-option').hidden = !configuration.model_enabled;
    byId('token-option').hidden = !configuration.write_token_required;
    if (configuration.mqtt_enabled) {
      refreshMqtt();
      setInterval(() => { if (!document.hidden) refreshMqtt(); }, 4000);
    }
    await refreshNodes();
    setInterval(() => { if (!document.hidden) refreshNodes().catch(() => {}); }, 6000);
    byId('inject').disabled = false;
    const saved = location.hash.slice(1);
    if (/^[a-f0-9]{32}$/.test(saved)) await openRun(saved, false);
    await Promise.all([loadHistory(), searchRunbooks(), loadEvaluation()]);
  } catch (error) {
    feedback(error.message);
  }
}

initialize();
