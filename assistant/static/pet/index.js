import { syncPetRegion } from './region.js';

const pet = document.querySelector('#pet-character');
const room = document.querySelector('#room-stage');
const canvas = pet.querySelector('canvas');
const reaction = document.querySelector('#pet-reaction');
const hint = document.querySelector('#pet-hint');
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const idleMotions = ['mtn_01', 'sample_01'];
const companionMotions = { wave: 'mtn_04', open_arms: 'mtn_02', tilt: 'mtn_03', heart: 'special_01',
  rainbow: 'special_02', rabbit: 'special_03', orb: 'sample_01', sway: 'mtn_01' };
const reactions = [
  ['mtn_04', '嗨。'],
  ['mtn_02', '我在。'],
  ['mtn_03', '嗯？'],
  ['special_01', '送你一颗心。'],
  ['special_02', '彩虹爱心！'],
  ['special_03', '兔兔魔法！'],
];
let nextIdle = 0;
let nextReaction = 0;
let pettedAt = -Infinity;
let reactionTimer;
let dragOrigin;

room.addEventListener('companion-motion', (event) => {
  if (reducedMotion.matches || !visible || document.hidden || !renderer) return;
  idleSeconds = 0;
  if (Object.hasOwn(companionMotions, event.detail)) renderer.playMotion(companionMotions[event.detail]);
  if (event.detail === 'still') renderer.stopMotion();
});

pet.addEventListener('pointerdown', (event) => {
  dragOrigin = undefined;
  if (event.button === 0 && pet.classList.contains('pywebview-drag-region')) {
    dragOrigin = { x: event.screenX, y: event.screenY };
    pet.setPointerCapture(event.pointerId);
  }
});

pet.addEventListener('click', (event) => {
  const origin = dragOrigin;
  dragOrigin = undefined;
  if (event.detail && origin && Math.hypot(event.screenX - origin.x, event.screenY - origin.y) > 6) return;
  const now = performance.now();
  if (now - pettedAt < 250) return;
  pettedAt = now;
  idleSeconds = 0;
  const [motion, text] = reactions[nextReaction];
  nextReaction = (nextReaction + 1) % reactions.length;
  if (!reducedMotion.matches) renderer?.playMotion(motion);
  reaction.textContent = text;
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
let renderer, interval;
let visible = false;
let lastFrame = 0;
let idleSeconds = 0;
let since;

room.addEventListener('pointermove', (event) => {
  idleSeconds = 0;
  const bounds = pet.getBoundingClientRect();
  const limit = (value) => Math.max(-1, Math.min(1, value));
  aim.x = limit((event.clientX - bounds.left - bounds.width / 2) / bounds.width * 2);
  aim.y = limit((bounds.top + bounds.height / 2 - event.clientY) / bounds.height * 2);
});

room.addEventListener('pointerleave', () => { aim.x = aim.y = 0; });

function animate() {
  if (!renderer || !visible || document.hidden) return;
  const now = performance.now();
  const elapsed = Math.min(now - lastFrame, 100);
  const ease = 1 - Math.exp(-elapsed / 115);
  lastFrame = now;
  gaze.x += (aim.x - gaze.x) * ease;
  gaze.y += (aim.y - gaze.y) * ease;
  const life = (now - since) / 1000;
  const blinkTime = (life + 1.25) % 4.8;
  const eyes = blinkTime < 0.19 ? 1 - Math.sin(Math.PI * blinkTime / 0.19) : 1;
  const breath = (1 - Math.cos(life * 1.65)) / 2;
  const touched = Math.max(0, 1 - (now - pettedAt) / 930);
  const delight = Math.sin(Math.PI * (1 - touched)) * Math.sqrt(touched);
  const hair = Math.sin(life * 2.1) * 0.21 + (aim.x - gaze.x) * 0.55;
  const speaking = room.dataset.speaking === 'true';
  const mouth = speaking ? 0.08 + 0.18 * Math.abs(Math.sin(life * 13) * Math.cos(life * 8)) : 0;
  const delta = elapsed / 1000;
  try {
    if (reducedMotion.matches) {
      idleSeconds = 0;
      renderer.stopMotion();
      renderer.draw(0, 0, 1, 0.25, 0, 0, 0);
      hint.textContent = '点击打招呼';
      clearInterval(interval);
      // Some WebViews apply the preference before notifying the media query listener.
      interval = setInterval(() => {
        if (!reducedMotion.matches) updateActivity();
      }, 250);
    } else {
      idleSeconds = speaking || renderer.motionPlaying ? 0 : idleSeconds + delta;
      if (idleSeconds >= 8) {
        renderer.playMotion(idleMotions[nextIdle]);
        nextIdle = (nextIdle + 1) % idleMotions.length;
        idleSeconds = 0;
      }
      renderer.draw(gaze.x, gaze.y, eyes, breath, delight, hair, mouth, delta);
    }
    canvas.hidden = false;
    pet.dataset.animated = 'true';
    syncPetRegion(canvas);
  } catch {
    showPoster();
  }
}

function updateActivity() {
  clearInterval(interval);
  if (!renderer) return;
  if (!visible || document.hidden) {
    idleSeconds = 0;
    renderer.stopMotion();
    return;
  }
  hint.textContent = reducedMotion.matches ? '点击打招呼' : '点击换个动作';
  lastFrame = performance.now();
  animate();
  if (renderer && !reducedMotion.matches) interval = setInterval(animate, 1000 / 30);
}

function showPoster() {
  clearInterval(interval);
  const previous = renderer;
  renderer = undefined;
  canvas.hidden = true;
  pet.dataset.animated = 'false';
  hint.textContent = '动效暂不可用';
  previous?.release();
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
  const { createRenderer } = await import('./renderer.js');
  renderer = await createRenderer(canvas, [...idleMotions, ...reactions.map(([motion]) => motion)]);
  since = performance.now();
  updateActivity();
}

start().catch(showPoster);
