// End-to-end checks with native Node WebSocket and an installed Chromium browser.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { access, mkdtemp, readFile, realpath, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { setTimeout as wait } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const tempRoot = await realpath(tmpdir());
const scratch = await mkdtemp(join(tempRoot, 'edgepulse-browser-'));
const database = join(scratch, 'test.sqlite3');
const profile = join(scratch, 'profile');
const python = process.env.PYTHON || 'python';
const mqttSmoke = process.env.EDGEPULSE_BROWSER_MQTT === '1';
const mqttPrefix = 'edgepulse/browser-test-' + process.pid;
const children = [];
let socket;
let mockCalls = 0;
const mock = createServer(async (request, response) => {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  const payload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  const { allowed_facts } = JSON.parse(payload.messages[1].content);
  const content = JSON.stringify({
    confirmed_facts: allowed_facts,
    hypotheses: [{ kb_id: 'novel', statement: '可能存在间歇性链路抖动。', verify_step: 'peers' }],
    next_readonly_check: 'logs', citations: ['MET-01', 'LOG-01', 'CTX-01']
  });
  mockCalls++;
  response.setHeader('Content-Type', 'application/json');
  response.end(JSON.stringify({ done: true, message: { content }, prompt_eval_count: 15, eval_count: 8 }));
});

function start(program, args) {
  const child = spawn(program, args, { cwd: root, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
  const state = { child, output: '', error: null };
  children.push(state);
  child.stdout.on('data', data => { state.output += data; });
  child.stderr.on('data', data => { state.output += data; });
  child.on('error', error => { state.error = error; });
  return state;
}

async function until(label, check) {
  const deadline = Date.now() + 9000;
  while (Date.now() < deadline) {
    for (const { child, output, error } of children) {
      if (error) throw error;
      if (child.exitCode !== null) throw new Error(output);
    }
    const result = await check();
    if (result) return result;
    await wait(50);
  }
  throw new Error('Timed out waiting for ' + label);
}

async function chromeExecutable() {
  if (process.env.CHROME) return process.env.CHROME;
  if (process.platform !== 'win32') return 'google-chrome';
  for (const path of [
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'
  ]) {
    try {
      await access(path);
      return path;
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
  throw new Error('Set CHROME to the path of an installed Chromium-based browser.');
}

try {
  const seed = start(python, ['eval.py', '--save', '--db', database]);
  await new Promise((resolve, reject) => {
    seed.child.on('error', reject);
    seed.child.on('exit', code => code === 0 ? resolve() : reject(new Error(seed.output)));
  });
  children.pop();
  await new Promise((resolve, reject) => {
    mock.once('error', reject);
    mock.listen(0, '127.0.0.1', resolve);
  });
  const args = ['app.py', '--port', '0', '--db', database, '--no-host-watch',
    '--ollama-model', 'browser-mock', '--ollama-url', 'http://127.0.0.1:' + mock.address().port];
  if (mqttSmoke) args.push('--mqtt-host', '127.0.0.1', '--mqtt-prefix', mqttPrefix);
  const app = start(python, args);
  const base = await until('the test server', () => app.output.match(/http:\/\/127\.0\.0\.1:\d+\//)?.[0]);
  start(await chromeExecutable(), [
    '--headless', '--disable-gpu', '--no-first-run', '--remote-debugging-port=0',
    '--user-data-dir=' + profile, 'about:blank'
  ]);
  const port = await until('Chrome debugging port', async () => {
    try {
      return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0].trim();
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  });
  const [tab] = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
  socket = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });

  let commandId = 0;
  const pending = new Map();
  const exceptions = [];
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.method === 'Runtime.exceptionThrown') exceptions.push(message.params.exceptionDetails);
    pending.get(message.id)?.(message);
    pending.delete(message.id);
  });

  async function cdp(method, params = {}) {
    const id = ++commandId;
    let timeout;
    let response;
    try {
      response = await new Promise((resolve, reject) => {
        timeout = setTimeout(() => reject(new Error('Chrome command timed out: ' + method)), 9000);
        pending.set(id, resolve);
        socket.send(JSON.stringify({ id, method, params }));
      });
    } finally {
      clearTimeout(timeout);
      pending.delete(id);
    }
    if (response.error) throw new Error(JSON.stringify(response.error));
    return response.result;
  }

  async function evaluate(expression) {
    const result = await cdp('Runtime.evaluate', { expression, returnByValue: true });
    if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }

  const click = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const readText = selector => evaluate(`document.querySelector(${JSON.stringify(selector)})?.textContent`);
  const setValue = (selector, value) => evaluate(`(() => {
    const input = document.querySelector(${JSON.stringify(selector)});
    input.value = ${JSON.stringify(value)};
    input.dispatchEvent(new Event('change'));
  })()`);
  const recordReady = () => until('a saved diagnostic report', async () =>
    (await readText('#message')) === '诊断记录已更新。');
  const openScenario = async (scenario, node) => {
    if (node) await setValue('#node-select', node);
    await setValue('#scenario-select', scenario);
    await click('#inject');
    await recordReady();
  };

  await cdp('Runtime.enable');
  await cdp('Page.enable');
  await cdp('Page.navigate', { url: base });
  await until('dashboard initialization', () => evaluate(`document.querySelectorAll('[data-node]').length === 5`));
  await until('host sample', async () => (await readText('#memory-value'))?.endsWith('%'));
  await until('evaluation results', async () => (await readText('#evaluation-summary'))?.includes('50/50'));
  await openScenario('mqtt_timeout', 'gateway-02');
  assert.match(await readText('#trace'), /等待人工决定/);
  await evaluate(`[...document.querySelectorAll('#citations button')].find(button => button.textContent === 'DOC-01').click()`);
  assert.equal(await evaluate(`document.querySelector('#evidence-DOC-01').open`), true);
  await setValue('#approval-note', '浏览器验证备注');
  await click('[data-decision=approve]');
  await recordReady();
  assert.match(await readText('#node-state'), /正常/);
  assert.match(await readText('#decision'), /浏览器验证备注/);
  assert.match(await evaluate(`document.querySelector('#report-download').download`), /^edgepulse-[a-f0-9]{32}\.json$/);
  const saved = await evaluate('location.hash');
  const previousDocument = await evaluate('performance.timeOrigin');
  await cdp('Page.reload');
  await until('the reloaded page', async () => (await evaluate('performance.timeOrigin')) !== previousDocument);
  await recordReady();
  assert.equal(await evaluate('location.hash'), saved);
  assert.match(await readText('#decision'), /已批准/);
  await openScenario('mqtt_timeout', 'gateway-03');
  await click('[data-decision=reject]');
  await recordReady();
  assert.match(await readText('#node-state'), /告警/);
  await openScenario('unknown');
  assert.equal(await readText('#report-title'), '证据不足');
  assert.match(await readText('#triage-result'), /待补充证据/);
  await openScenario('single_gateway_offline');
  assert.match(await readText('#triage-result'), /KB-07 v1/);
  await openScenario('broker_disconnect');
  assert.match(await readText('#triage-result'), /KB-08 v1/);
  await openScenario('similar_mqtt');
  assert.match(await readText('#triage-result'), /相似参考/);
  assert.equal(await evaluate(`document.querySelector('#approval').hidden`), true);
  await click('#use-model');
  await openScenario('mqtt_timeout');
  assert.equal(mockCalls, 0);
  await openScenario('unknown');
  assert.equal(mockCalls, 1);
  assert.match(await readText('.triage-facts'), /已确认事实.*MET-01/s);
  assert.doesNotMatch(await readText('.triage-facts'), /链路抖动/);
  assert.match(await readText('.triage-hypotheses'), /待验证假设.*链路抖动/s);
  assert.match(await readText('#triage-result'), /下一步只读核查/);
  assert.equal(await evaluate("document.querySelector('#approval').hidden"), true);
  console.log('Model opt-in, exact-route bypass, separated facts and hypotheses: OK');
  await openScenario('healthy');
  assert.equal(await readText('#report-title'), '节点正常');
  await setValue('#history-filter', 'approved');
  await until('filtered history', () => evaluate(`
    document.querySelectorAll('#history-items .history-row').length === 1 &&
    document.querySelector('#history-items [data-state=approved]') !== null
  `));
  assert.doesNotMatch(await readText('#history-items'), /已驳回/);
  await setValue('#runbook-query', 'NXDOMAIN');
  await click('#runbook-form button');
  await until('the searched runbook', async () => {
    const text = await readText('#runbook-results');
    return text?.includes('DOC-05') && !text.includes('DOC-01');
  });
  for (const [scenario, kb, metric] of [
    ['ner_ground_fault', 'KB-09', '0x0402'],
    ['motor_overload_trip', 'KB-10', '0x0410'],
    ['single_relay_crc_timeout', 'KB-11', '2 个应答'],
    ['rs485_bus_loss', 'KB-12', '0 个应答']
  ]) {
    await openScenario(scenario);
    assert.ok((await readText('#triage-result')).includes(kb));
    assert.ok((await readText('#evidence-MET-01')).includes(metric));
    const approvalHidden = await evaluate("document.querySelector('#approval').hidden");
    assert.equal(approvalHidden, kb === 'KB-12');
    if (kb === 'KB-11') {
      await click('#reviewed-evidence');
      await click('[data-decision=approve]');
      await recordReady();
      assert.match(await readText('#decision'), /批准/);
    }
  }
  await setValue('#runbook-scope', 'knowledge');
  for (const [address, expected] of [['0x0402', 'KB-09'], ['0x0410', 'KB-10']]) {
    await setValue('#runbook-query', address);
    await click('#runbook-form button');
    try {
      await until('register search ' + address, async () => (await readText('#runbook-results'))?.includes(expected));
    } catch (error) {
      throw new Error(address + ' search results: ' + await readText('#runbook-results'), { cause: error });
    }
    assert.equal(await evaluate("document.querySelectorAll('#runbook-results details').length"), 1);
  }
  console.log('Modbus snapshots, scoped approval and exact register search: OK');
  if (mqttSmoke) {
    await until('MQTT subscription', async () => (await readText('#mqtt-state'))?.includes('已订阅'));
    const publication = start(python, ['mqtt_lab.py', '--prefix', mqttPrefix, '--code', 'MQTT_TIMEOUT']);
    await new Promise((resolve, reject) => {
      publication.child.on('error', reject);
      publication.child.on('exit', code => code === 0 ? resolve() : reject(new Error(publication.output)));
    });
    children.pop();
    await until('an MQTT observation', () => evaluate(`Boolean(document.querySelector('#mqtt-nodes button'))`));
    await click('#mqtt-nodes button');
    await recordReady();
    assert.equal(await readText('#chart-title'), '已接收的异常心跳');
    assert.equal(await evaluate(`document.querySelector('#approval').hidden`), true);
    console.log('MQTT broker publication and read-only browser incident: OK');
  }
  await cdp('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
  assert.equal(await evaluate('document.documentElement.scrollWidth === innerWidth'), true);
  console.log('Dashboard interactions, SSE, history, search, saved approval and mobile width: OK');

  await cdp('Page.navigate', { url: pathToFileURL(join(root, 'tutorial.html')).href });
  await until('offline tutorial', async () => (await readText('#verdict'))?.includes('通过核验'));
  assert.match(await readText('#alert'), /^触发告警/);
  await setValue('#limit', '4');
  assert.match(await readText('#alert'), /^未触发告警/);
  await click('[data-pattern=interrupted]');
  assert.match(await readText('#streaks'), /0 → 1 → 0 → 1/);
  await click('[value=DOC-99]');
  assert.match(await readText('#verdict'), /查不到编号 DOC-99/);
  for (let tick = 0; tick < 3; tick++) await click('[data-memory="93"]');
  assert.match(await readText('#memory-state'), /^内存告警/);
  await click('[data-memory="82"]');
  await click('[data-memory="87"]');
  assert.match(await readText('#memory-state'), /连续 0 次/);
  for (let tick = 0; tick < 3; tick++) await click('[data-memory="82"]');
  assert.match(await readText('#memory-state'), /^正常/);
  assert.equal(await evaluate(`[...document.querySelectorAll('nav a')].every(link => document.getElementById(link.hash.slice(1)))`), true);
  assert.equal(await evaluate('document.documentElement.scrollWidth === innerWidth'), true);
  assert.deepEqual(exceptions, []);
  console.log('Offline threshold, citation and recovery experiments, anchors and mobile width: OK');
} finally {
  socket?.close();
  if (mock.listening) await new Promise(resolve => mock.close(resolve));
  for (const { child } of children.reverse()) child.kill();
  await wait(500);
  const absolute = await realpath(scratch);
  if (dirname(absolute) === tempRoot && absolute === scratch) {
    await rm(absolute, { recursive: true, force: true, maxRetries: 6, retryDelay: 200 });
  }
}
