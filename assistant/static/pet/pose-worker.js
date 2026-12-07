let pose;

async function load() {
  const response = await fetch(new URL('./pose.wasm', import.meta.url));
  if (!response.ok) throw new Error('Desktop pet runtime unavailable.');
  const { instance } = await WebAssembly.instantiate(await response.arrayBuffer());
  pose = instance.exports;
  if (!pose.pet_init()) throw new Error('The bundled Live2D model could not be loaded.');
  self.postMessage({ ready: true });
}

self.addEventListener('message', (event) => {
  if (!pose) return;
  try {
    const count = pose.pet_frame(...event.data);
    if (!count) throw new Error('The Live2D pose produced no geometry.');
    const vertices = new Float32Array(pose.memory.buffer, pose.pet_vertices(), count).slice();
    const draws = new Uint32Array(pose.memory.buffer, pose.pet_draws(), pose.pet_draw_length()).slice();
    self.postMessage({ vertices, draws }, [vertices.buffer, draws.buffer]);
  } catch {
    self.postMessage({ failed: true });
  }
});

load().catch(() => self.postMessage({ failed: true }));
