const stages = [
  {
    phase: 'normal', status: '通信正常', title: '网关收到回应',
    description: '网关定期发送心跳。收到中转服务的回应，就说明这条通信链路畅通。',
    label: '当前状态', evidence: '请求已发送 · 回应已收到', action: '模拟心跳超时',
  },
  {
    phase: 'fault', status: '等待回应超时', title: '回应没有回来',
    description: '网关继续发送心跳，超过等待时间后，记录一次异常。',
    label: '连续异常', evidence: '', action: '正在观察',
  },
  {
    phase: 'alert', status: '诊断已触发', title: '连续三次，触发告警',
    description: '连续三次心跳超时后，EdgePulse 创建诊断记录，把网关和本轮异常关联起来。',
    label: '告警依据', evidence: '连续异常 3 / 3 · MQTT_TIMEOUT', action: '查看排查依据',
  },
  {
    phase: 'diagnose', status: '等待人工确认', title: '沿着证据排查',
    description: '日志指向回应超时。先检查消息中转服务能否连通，再对照其他网关，判断影响范围。',
    label: '日志与手册 DOC-01', evidence: '等待 PINGRESP 超时 · 核对连通性和心跳周期', action: '批准模拟恢复',
  },
  {
    phase: 'recovered', status: '模拟恢复完成', title: '心跳恢复往返',
    description: '人工批准后，演练中的网关恢复正常。请求和回应重新往返。',
    label: '演练结果', evidence: '恢复已批准 · 虚拟网关正常', action: '再演一遍',
  },
];

const byId = id => document.getElementById(id);
const stage = byId('stage');
const timeline = [...byId('timeline').children];
const advance = byId('advance');
const restart = byId('restart');
const motionPreference = matchMedia('(prefers-reduced-motion: reduce)');
let step = 0;
let timer;
let scene;

function show(index, missed = 0) {
  step = index;
  const data = stages[index];
  stage.dataset.phase = data.phase;
  byId('step-count').textContent = `0${index + 1} / 05`;
  byId('scene-status').textContent = data.status;
  byId('step-title').textContent = data.title;
  byId('step-description').textContent = data.description;
  byId('evidence-label').textContent = data.label;
  byId('evidence-value').textContent = missed ? `${missed} / 3 次超时` : data.evidence;
  advance.firstChild.textContent = data.action + ' ';
  // Keep keyboard focus on the same control while the three observations play.
  advance.setAttribute('aria-disabled', String(index === 1));
  restart.hidden = index === 0;
  timeline.forEach((item, i) => {
    item.toggleAttribute('data-complete', i < index);
    if (i === index) item.setAttribute('aria-current', 'step');
    else item.removeAttribute('aria-current');
  });
  scene?.setPhase(data.phase);
}

function runFault(missed) {
  show(1, missed);
  timer = setTimeout(() => {
    if (missed === 3) show(2);
    else runFault(missed + 1);
  }, 1100);
}

function reset() {
  clearTimeout(timer);
  show(0);
  advance.focus();
}

advance.addEventListener('click', () => {
  if (step === 0) runFault(1);
  else if (step === 4) reset();
  else if (step > 1) show(step + 1);
});
restart.addEventListener('click', reset);

function useFallback() {
  stage.classList.remove('has-three');
  byId('render-note').hidden = false;
}

try {
  const { createScene } = await import('./scene.js');
  scene = createScene(byId('scene'), motionPreference, useFallback);
  stage.classList.add('has-three');
  scene.setPhase(stages[step].phase);
} catch {
  useFallback();
}
