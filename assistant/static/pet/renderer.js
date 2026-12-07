import {
  CubismFramework, CubismMatrix44, CubismMoc, CubismPose, CubismRenderer_WebGL,
} from './cubism-framework.js';

async function modelFile(name) {
  const response = await fetch(new URL(`./mao/${name}`, import.meta.url));
  if (!response.ok) throw new Error(`Missing Mao asset: ${name}`);
  return response.arrayBuffer();
}

export async function createRenderer(canvas) {
  const image = new Image();
  image.src = new URL('./mao/texture_00.png', import.meta.url);
  const [modelBytes, poseBytes] = await Promise.all([
    modelFile('Mao.moc3'), modelFile('Mao.pose3.json'), image.decode(),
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

  const renderer = new CubismRenderer_WebGL();
  renderer.initialize(model);
  renderer.startUp(gl);
  renderer.setIsPremultipliedAlpha(true);
  const matrix = new CubismMatrix44();
  // Frame Mao's face and hat in the room and compact window.
  matrix.scale(2.84, 2.84);
  matrix.translate(0.11, -0.99);
  renderer.setMvpMatrix(matrix);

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
  return {
    draw(x, y, eyes, breath, delight, hair, mouth) {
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
      model.update();

      const scale = Math.min(window.devicePixelRatio || 1, 2);
      const size = Math.max(1, Math.round(canvas.parentElement.clientWidth * scale));
      if (canvas.width !== size || canvas.height !== size) canvas.width = canvas.height = size;
      gl.viewport(0, 0, size, size);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      renderer.setRenderState(null, [0, 0, size, size]);
      renderer.drawModel();
    },
    release() {
      renderer.release();
      gl.deleteTexture(texture);
      moc.deleteModel(model);
      moc.release();
    },
  };
}
