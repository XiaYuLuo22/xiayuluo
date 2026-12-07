import {
  CubismFramework, CubismMatrix44, CubismMoc, CubismMotion, CubismMotionManager,
  CubismPose, CubismRenderer_WebGL, csmVector,
} from './cubism-framework.js';

async function modelFile(name) {
  const response = await fetch(new URL(`./mao/${name}`, import.meta.url));
  if (!response.ok) throw new Error(`Missing Mao asset: ${name}`);
  return response.arrayBuffer();
}

export async function createRenderer(canvas, motionNames = []) {
  const image = new Image();
  image.src = new URL('./mao/texture_00.png', import.meta.url);
  const [modelBytes, poseBytes, motionFiles] = await Promise.all([
    modelFile('Mao.moc3'), modelFile('Mao.pose3.json'),
    Promise.all(motionNames.map(async (name) => [
      name, await modelFile(`motions/${name}.motion3.json`).catch(() => null),
    ])),
    image.decode(),
  ]);
  const gl = canvas.getContext('webgl', { alpha: true, antialias: true });
  if (!gl) throw new Error('WebGL is unavailable.');

  CubismFramework.startUp();
  CubismFramework.initialize();
  const moc = CubismMoc.create(modelBytes, true);
  const model = moc?.createModel();
  if (!model) throw new Error('The Mao model could not be loaded.');
  const pose = CubismPose.create(poseBytes, poseBytes.byteLength);
  pose.reset(model);
  model.saveParameters();

  const renderer = new CubismRenderer_WebGL();
  renderer.initialize(model);
  renderer.startUp(gl);
  renderer.setIsPremultipliedAlpha(true);
  const matrix = new CubismMatrix44();

  const texture = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, texture);
  gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, image);
  renderer.bindTexture(0, texture);

  const ids = CubismFramework.getIdManager();
  const setParameter = (id, value) => model.setParameterValueById(ids.getId(id), value);
  const blinkIds = new csmVector();
  blinkIds.pushBack(ids.getId('ParamEyeLOpen'));
  blinkIds.pushBack(ids.getId('ParamEyeROpen'));
  const lipIds = new csmVector();
  lipIds.pushBack(ids.getId('ParamA'));
  const motionPlayer = new CubismMotionManager();
  const motions = new Map();
  for (const [name, bytes] of motionFiles) {
    if (!bytes) continue;
    try {
      const motion = CubismMotion.create(bytes, bytes.byteLength);
      motion.setEffectIds(blinkIds, lipIds);
      motion.setIsLoop(false);
      motions.set(name, motion);
    } catch {
      // An unavailable gesture leaves gaze, blinking and speech animation usable.
    }
  }
  return {
    get motionPlaying() { return !motionPlayer.isFinished(); },
    playMotion(name) {
      const motion = motions.get(name);
      if (motion) motionPlayer.startMotionPriority(motion, false, 1);
    },
    stopMotion() {
      motionPlayer.stopAllMotions();
      pose.reset(model);
    },
    draw(x, y, eyes, breath, delight, hair, mouth, delta = 0) {
      model.loadParameters();
      setParameter('ParamAngleX', x * 16);
      setParameter('ParamAngleY', y * 11);
      setParameter('ParamAngleZ', x * -4 + delight * 4);
      setParameter('ParamEyeBallX', x * 0.64);
      setParameter('ParamEyeBallY', y * 0.55);
      setParameter('ParamEyeLOpen', eyes);
      setParameter('ParamEyeROpen', eyes);
      setParameter('ParamEyeLSmile', delight);
      setParameter('ParamEyeRSmile', delight);
      setParameter('ParamCheek', delight * 0.34);
      setParameter('ParamA', Math.max(delight * 0.19, mouth));
      setParameter('ParamBodyAngleX', x * 3);
      setParameter('ParamBreath', breath);
      setParameter('ParamHairFront', hair * 0.40);
      setParameter('ParamHairSideL', hair * 0.45);
      setParameter('ParamHairSideR', -hair * 0.40);
      if (!motionPlayer.isFinished()) {
        motionPlayer.updateMotion(model, delta);
        if (motionPlayer.isFinished()) pose.reset(model);
        else pose.updateParameters(model, delta);
      }
      if (mouth > 0) setParameter('ParamA', mouth);
      model.update();

      const scale = Math.min(window.devicePixelRatio || 1, 2);
      const width = Math.max(1, Math.round(canvas.parentElement.clientWidth * scale));
      const height = Math.max(1, Math.round(canvas.parentElement.clientHeight * scale));
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
        // Frame the full rig, with space to the left for the wand and above for its effects.
        const zoom = 1.23;
        const horizontal = zoom * height / width;
        matrix.scale(horizontal, zoom);
        matrix.translate(0.16 * horizontal, -0.038 * zoom);
        renderer.setMvpMatrix(matrix);
      }
      gl.viewport(0, 0, width, height);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      renderer.setRenderState(null, [0, 0, width, height]);
      renderer.drawModel();
    },
    release() {
      motionPlayer.release();
      for (const motion of motions.values()) motion.release();
      renderer.release();
      gl.deleteTexture(texture);
      moc.deleteModel(model);
      moc.release();
    },
  };
}
