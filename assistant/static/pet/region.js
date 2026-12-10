const actor = document.createElement('canvas');
const mask = document.createElement('canvas');
const actorContext = actor.getContext('2d');
const context = mask.getContext('2d', { willReadFrequently: true });
const stage = document.querySelector('#room-stage');
const pet = document.querySelector('#pet-character');
let lastUpdate = 0;
let previous = '';
let busy = false;
let compact = document.body.classList.contains('desktop-pet');
let generation = 0;

new MutationObserver(() => {
  const enabled = document.body.classList.contains('desktop-pet');
  if (enabled === compact) return;
  compact = enabled;
  generation += 1;
  previous = '';
}).observe(document.body, { attributes: true, attributeFilter: ['class'] });

export function syncPetRegion(artwork) {
  const bridge = window.pywebview?.api;
  if (!document.body.classList.contains('desktop-pet')) {
    previous = '';
    return;
  }
  const now = performance.now();
  if (!bridge?.clip_window || busy || now - lastUpdate < 65 || document.hidden) return;
  lastUpdate = now;
  const width = Math.ceil(innerWidth / 2), height = Math.ceil(innerHeight / 2);
  if (width !== mask.width || height !== mask.height) {
    actor.width = mask.width = width;
    actor.height = mask.height = height;
    artwork ||= pet.querySelector('img');
  }
  const sx = width / innerWidth, sy = height / innerHeight;
  if (artwork && (artwork instanceof HTMLCanvasElement || artwork.complete && artwork.naturalWidth)) {
    const bounds = pet.getBoundingClientRect();
    actorContext.clearRect(0, 0, width, height);
    actorContext.drawImage(artwork, bounds.left * sx, bounds.top * sy, bounds.width * sx, bounds.height * sy);
  }
  context.clearRect(0, 0, width, height);
  context.drawImage(actor, 0, 0);
  const bubbles = document.querySelectorAll('.room-shortcuts button, #desktop-pet-toggle, #pet-reaction, #pet-utterance, '
    + '#room-transcription, #room-speech-issue, .room-stop-actions button, #room-task-count, #toast, .room-shortcuts button > span:not(.room-shortcut-icon), #desktop-pet-label');
  for (const bubble of bubbles) {
    const bounds = bubble.getBoundingClientRect();
    if (!bounds.width || !bounds.height || Number(getComputedStyle(bubble).opacity) <= .1
        || Number(getComputedStyle(bubble.closest('button') || bubble).opacity) <= .1) continue;
    const x = bounds.left * sx, y = bounds.top * sy, w = bounds.width * sx, h = bounds.height * sy;
    context.beginPath();
    if (bubble.matches('.room-shortcuts button, #desktop-pet-toggle')) {
      context.ellipse(x + w / 2, y + h / 2, w / 2, h / 2, 0, 0, Math.PI * 2);
    } else {
      context.roundRect(x, y, w, h, Math.min(5, w / 2, h / 2));
    }
    context.fill();
  }
  const pixels = context.getImageData(0, 0, width, height).data;
  const runs = [];
  for (let y = 0; y < height; y += 1) {
    let start = -1;
    for (let x = 0; x <= width; x += 1) {
      if (x < width && pixels[(y * width + x) * 4 + 3] >= 18) {
        if (start < 0) start = x;
      } else if (start >= 0) {
        runs.push([y, start, x]);
        start = -1;
      }
    }
  }
  const key = JSON.stringify([width, height, runs]);
  if (!runs.length || key === previous) return;
  busy = true;
  const submitted = generation;
  void bridge.clip_window(width, height, runs).then((ok) => {
    if (generation === submitted) previous = ok ? key : '';
  }).catch(() => { previous = ''; }).finally(() => { busy = false; });
}

let grace;
stage.addEventListener('pointerenter', () => {
  clearTimeout(grace);
  if (window.pywebview?.api?.clip_window) stage.dataset.bubbles = 'true';
});
stage.addEventListener('pointerleave', () => {
  grace = setTimeout(() => { delete stage.dataset.bubbles; }, 800);
});

setInterval(() => {
  syncPetRegion(pet.dataset.animated === 'true' ? undefined : pet.querySelector('img'));
}, 125);
