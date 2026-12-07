const pet = document.querySelector('#pet-character');
const room = document.querySelector('#room-stage');
const canvas = pet.querySelector('canvas');
const reaction = document.querySelector('#pet-reaction');
const hint = document.querySelector('#pet-hint');
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const greetings = ['嗨。', '我在。', '嗯？'];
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
let renderer, interval;
let visible = false;
let lastFrame = 0;
let since;

room.addEventListener('pointermove', (event) => {
  const bounds = pet.getBoundingClientRect();
  const limit = (value) => Math.max(-1, Math.min(1, value));
  aim.x = limit((event.clientX - bounds.left - bounds.width / 2) / bounds.width * 2);
  aim.y = limit((bounds.top + bounds.height / 2 - event.clientY) / bounds.height * 2);
});

room.addEventListener('pointerleave', () => { aim.x = aim.y = 0; });

function animate() {
  if (!renderer || !visible || document.hidden) return;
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
  const hair = Math.sin(life * 2.1) * 0.21 + (aim.x - gaze.x) * 0.55;
  const mouth = room.dataset.speaking === 'true' ? 0.08 + 0.18 * Math.abs(Math.sin(life * 13) * Math.cos(life * 8)) : 0;
  try {
    renderer.draw(...(reducedMotion.matches
      ? [0, 0, 1, 0.25, 0, 0, 0]
      : [gaze.x, gaze.y, eyes, breath, delight, hair, mouth]));
    canvas.hidden = false;
    pet.dataset.animated = 'true';
  } catch {
    showPoster();
  }
}

function updateActivity() {
  clearInterval(interval);
  if (visible && renderer && !document.hidden) {
    animate();
    if (renderer && !reducedMotion.matches) interval = setInterval(animate, 1000 / 30);
  }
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
  renderer = await createRenderer(canvas);
  since = performance.now();
  updateActivity();
}

start().catch(showPoster);
