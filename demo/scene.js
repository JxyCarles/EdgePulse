import * as THREE from './vendor/three.module.min.js';

const CYAN = 0x65dcd6;
const LIME = 0xc5eb92;
const AMBER = 0xff976d;
const BACKGROUND = 0x11211e;

function box(parent, material, size, position) {
  const mesh = new THREE.Mesh(new THREE.BoxGeometry(...size), material);
  mesh.position.set(...position);
  parent.add(mesh);
  return mesh;
}

function lit(color, roughness = 0.64) {
  return new THREE.MeshStandardMaterial({ color, roughness });
}

function flat(color) {
  return new THREE.MeshBasicMaterial({ color });
}

function addPlatform(parent) {
  box(parent, lit(0x39564e), [2.92, .17, 2.52], [0, .086, 0]);
  box(parent, lit(0x233f38), [2.66, .13, 2.28], [0, .235, 0]);
  return box(parent, flat(0x66867a), [2.54, .045, .045], [0, .202, 1.17]);
}

function addGateway(parent) {
  const base = lit(0x4c7f73);
  const face = lit(0x203a32);
  const metal = lit(0x9cbbb0);
  const linkLed = flat(CYAN);
  box(parent, base, [1.87, .5, 1.22], [0, .61, 0]);
  box(parent, metal, [1.83, .10, 1.18], [0, .91, 0]);
  box(parent, face, [1.7, .30, .045], [0, .62, .61]);
  for (const x of [-.62, -.3, .02]) {
    box(parent, metal, [.2, .14, .025], [x, .62, .64]);
    box(parent, face, [.125, .075, .026], [x, .62, .658]);
  }
  box(parent, linkLed, [.12, .065, .03], [.63, .66, .65]);
  for (const x of [-.72, .72]) {
    box(parent, face, [.075, .91, .075], [x, 1.35, -.4]);
    box(parent, metal, [.088, .14, .088], [x, 1.82, -.4]);
  }
  return linkLed;
}

function addBroker(parent) {
  const shell = lit(0x9cb4a9);
  const face = lit(0x28483f);
  const led = flat(LIME);
  for (const y of [.54, .94, 1.34]) {
    box(parent, shell, [1.66, .31, 1.17], [0, y, 0]);
    box(parent, face, [1.51, .20, .035], [0, y, .595]);
    for (const x of [-.54, -.39, -.24, -.09]) {
      box(parent, shell, [.058, .083, .028], [x, y, .622]);
    }
    box(parent, led, [.095, .047, .026], [.58, y, .625]);
  }
}

function addMonitor(parent) {
  const frame = lit(0x709488);
  const inset = lit(0x112a25);
  const bars = flat(LIME);
  box(parent, frame, [.83, .09, .6], [0, .373, .16]);
  box(parent, frame, [.21, .42, .2], [0, .59, .16]);
  box(parent, frame, [1.95, 1.11, .20], [0, 1.18, .16]);
  box(parent, inset, [1.75, .91, .027], [0, 1.2, .27]);
  box(parent, bars, [.60, .047, .03], [-.35, 1.46, .29]);
  for (const [i, height] of [.17, .31, .24, .39, .32].entries()) {
    box(parent, bars, [.135, height, .03], [-.54 + i * .268, .875 + height / 2, .29]);
  }
  return bars;
}

function path(parent, points, color, radius) {
  const curve = new THREE.CatmullRomCurve3(points.map(point => new THREE.Vector3(...point)));
  const material = flat(color);
  parent.add(new THREE.Mesh(new THREE.TubeGeometry(curve, 36, radius, 6), material));
  return { curve, material };
}

function signal(parent, curve, color) {
  const head = new THREE.Mesh(new THREE.SphereGeometry(.105, 12, 8), flat(color));
  const tails = [1, 2, 3].map(index => {
    const material = new THREE.MeshBasicMaterial({ color, transparent: true, opacity: .42 / index, depthWrite: false });
    return new THREE.Mesh(new THREE.SphereGeometry(.10 - index * .017, 10, 6), material);
  });
  parent.add(head, ...tails);
  return (progress, active, still) => {
    head.visible = active;
    if (active) curve.getPointAt(progress, head.position);
    tails.forEach((tail, index) => {
      const offset = progress - (index + 1) * .031;
      tail.visible = active && !still && offset >= 0;
      if (tail.visible) curve.getPointAt(offset, tail.position);
    });
  };
}

export function createScene(container, reducedMotion, fallback) {
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 1.75));
  renderer.domElement.setAttribute('aria-hidden', 'true');
  const scene = new THREE.Scene();
  const camera = new THREE.OrthographicCamera();
  camera.position.set(0, 8.5, 16);
  camera.lookAt(0, .55, 0);
  scene.add(new THREE.HemisphereLight(0xe3fff4, BACKGROUND, 2.1));
  const key = new THREE.DirectionalLight(0xecfff4, 2.4);
  key.position.set(-6, 9, 7);
  scene.add(key);
  const grid = new THREE.GridHelper(28, 56, 0x304840, 0x253b34);
  grid.position.y = -.04;
  grid.material.transparent = true;
  grid.material.opacity = .56;
  scene.add(grid);

  const nodes = [-4.95, 0, 4.95].map(x => {
    const node = new THREE.Group();
    node.position.x = x;
    scene.add(node);
    return { node, edge: addPlatform(node) };
  });
  const led = addGateway(nodes[0].node);
  addBroker(nodes[1].node);
  const screen = addMonitor(nodes[2].node);
  const outgoing = path(scene, [[-3.5, .27, -.50], [-2.5, .36, -.50], [-1.45, .27, -.50]], 0x489e96, .025);
  const returning = path(scene, [[-1.45, .27, .50], [-2.5, .36, .50], [-3.5, .27, .50]], 0x829c53, .025);
  const alert = path(scene, [[-4.95, .25, 1.28], [-4.8, .25, 2.27], [0, .25, 2.50], [4.8, .25, 2.27], [4.95, .25, 1.28]], 0x49665c, .020);
  const requestDot = signal(scene, outgoing.curve, CYAN);
  const responseDot = signal(scene, returning.curve, LIME);
  const alertDot = signal(scene, alert.curve, AMBER);

  const timeoutMarker = new THREE.Group();
  const timeoutMaterial = flat(AMBER);
  for (const rotation of [-Math.PI / 4, Math.PI / 4]) {
    const stroke = box(timeoutMarker, timeoutMaterial, [.30, .042, .042], [0, 0, 0]);
    stroke.rotation.y = rotation;
  }
  timeoutMarker.position.set(-2.48, .38, .50);
  scene.add(timeoutMarker);

  let phase = '';
  let started = performance.now();
  let frame = 0;
  let stopped = false;

  function render(now) {
    const time = Math.max(0, (now - started) / 1000);
    const still = reducedMotion.matches;
    const normal = phase === 'normal' || phase === 'recovered';
    const warned = phase === 'alert' || phase === 'diagnose';
    const interval = phase === 'fault' ? 1.1 : 1.8;
    const beat = (time % interval) / interval;
    requestDot(still ? .5 : Math.min(1, beat / .44), still || beat < .44, still);
    responseDot(still ? .56 : Math.max(0, (beat - .47) / .47), normal && (still || (beat >= .47 && beat < .94)), still);
    alertDot(still ? .88 : Math.min(1, time / 1.15), phase === 'alert' && (still || time <= 1.15), still);
    timeoutMarker.visible = !normal;
    timeoutMarker.scale.setScalar(still || warned ? 1.15 : .85 + .27 * Math.sin(time * 6) ** 2);
    renderer.render(scene, camera);
  }

  function animate(now) {
    frame = 0;
    if (stopped) return;
    render(now);
    if (!reducedMotion.matches) frame = requestAnimationFrame(animate);
  }

  function redraw() {
    cancelAnimationFrame(frame);
    animate(performance.now());
  }

  function resize() {
    const { clientWidth: width, clientHeight: height } = container;
    if (!width || !height) return;
    const span = Math.max(16.7, 4.4 * width / height);
    const vertical = span * height / width;
    camera.left = -span / 2;
    camera.right = span / 2;
    camera.top = vertical / 2;
    camera.bottom = -vertical / 2;
    camera.updateProjectionMatrix();
    renderer.setSize(width, height, false);
    redraw();
  }

  const observer = new ResizeObserver(resize);
  renderer.domElement.addEventListener('webglcontextlost', () => {
    stopped = true;
    cancelAnimationFrame(frame);
    observer.disconnect();
    reducedMotion.removeEventListener('change', redraw);
    renderer.domElement.remove();
    fallback();
  }, { once: true });
  container.append(renderer.domElement);
  observer.observe(container);
  reducedMotion.addEventListener('change', redraw);

  return {
    setPhase(nextPhase) {
      if (nextPhase === phase || stopped) return;
      phase = nextPhase;
      started = performance.now();
      const healthy = phase === 'normal' || phase === 'recovered';
      const warned = phase === 'alert' || phase === 'diagnose';
      led.color.setHex(healthy ? CYAN : AMBER);
      screen.color.setHex(warned ? AMBER : LIME);
      nodes[0].edge.material.color.setHex(healthy ? 0x66867a : AMBER);
      nodes[2].edge.material.color.setHex(warned ? AMBER : 0x66867a);
      returning.material.color.setHex(healthy ? 0x829c53 : 0x6c5143);
      alert.material.color.setHex(warned ? 0xb67d5d : 0x49665c);
      resize();
    },
  };
}
