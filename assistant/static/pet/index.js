import { createRenderer } from './renderer.js';

const pet = document.querySelector('#pet-character');
const room = document.querySelector('#room-stage');
const canvas = pet.querySelector('canvas');
const reaction = document.querySelector('#pet-reaction');
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const greetings = ['汪！', '蹭蹭～', '再摸一下？'];
let greeting = 0;
let pettedAt = -Infinity;
let reactionTimer;

pet.addEventListener('click', () => {
  pettedAt = performance.now();
  reaction.textContent = greetings[greeting];
  greeting = (greeting + 1) % greetings.length;
  clearTimeout(reactionTimer);
  pet.classList.remove('petted');
  void pet.offsetWidth;
  pet.classList.add('petted');
  reactionTimer = setTimeout(() => {
    pet.classList.remove('petted');
    reaction.textContent = '';
  }, 2100);
});

const aim = { x: 0, y: 0 };
const gaze = { x: 0, y: 0 };
let draw, worker, interval;
let ready = false;
let visible = false;
let pending = false;
let pendingReducedMotion = false;
let lastFrame = 0;
let since = performance.now();

room.addEventListener('pointermove', (event) => {
  const bounds = pet.getBoundingClientRect();
  const limit = (value) => Math.max(-1, Math.min(1, value));
  aim.x = limit((event.clientX - bounds.left - bounds.width / 2) / bounds.width * 2);
  aim.y = limit((bounds.top + bounds.height / 2 - event.clientY) / bounds.height * 2);
});

room.addEventListener('pointerleave', () => { aim.x = aim.y = 0; });

function animate() {
  if (!ready || !visible || document.hidden || pending) return;
  const now = performance.now();
  const ease = 1 - Math.exp(-Math.min(now - lastFrame, 100) / 115);
  lastFrame = now;
  gaze.x += (aim.x - gaze.x) * ease;
  gaze.y += (aim.y - gaze.y) * ease;
  const life = (now - since) / 1000;
  const blinkTime = (life + 1.25) % 4.8;
  const eyes = blinkTime < 0.19 ? 1 - Math.sin(Math.PI * blinkTime / 0.19) : 1;
  const breath = (1 - Math.cos(life * 1.65)) / 2;
  const touched = Math.max(0, 1 - (now - pettedAt) / 930);
  const delight = Math.sin(Math.PI * (1 - touched)) * Math.sqrt(touched);
  const bob = delight * Math.cos((1 - touched) * 7);
  pending = true;
  pendingReducedMotion = reducedMotion.matches;
  worker.postMessage(pendingReducedMotion
    ? [0, 0, 1, 0.25, 0, 0]
    : [gaze.x, gaze.y, eyes, breath, delight, bob]);
}

function updateActivity() {
  clearInterval(interval);
  if (visible && ready && !document.hidden) {
    animate();
    if (!reducedMotion.matches) interval = setInterval(animate, 1000 / 30);
  }
}

function showPoster() {
  clearInterval(interval);
  ready = false;
  worker?.terminate();
  canvas.hidden = true;
  pet.dataset.animated = 'false';
}

new IntersectionObserver(([entry]) => {
  visible = entry.isIntersecting;
  updateActivity();
}).observe(pet);
new ResizeObserver(animate).observe(pet);
document.addEventListener('visibilitychange', updateActivity);
reducedMotion.addEventListener('change', updateActivity);
canvas.addEventListener('webglcontextlost', showPoster, { once: true });

async function start() {
  const texture = new Image();
  texture.src = new URL('./wanko-texture.png', import.meta.url);
  await texture.decode();
  draw = createRenderer(canvas, texture);

  worker = new Worker(new URL('./pose-worker.js', import.meta.url), { type: 'module' });
  worker.addEventListener('error', showPoster);
  worker.addEventListener('message', ({ data: frame }) => {
    if (frame.failed) return showPoster();
    if (frame.ready) {
      ready = true;
      since = performance.now();
      return updateActivity();
    }
    pending = false;
    if (!ready || !visible || document.hidden) return;
    if (pendingReducedMotion !== reducedMotion.matches) return animate();
    draw(frame.data);
    canvas.hidden = false;
    pet.dataset.animated = 'true';
  });
}

start().catch(showPoster);
