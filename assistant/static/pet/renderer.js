const vertexSource = `
attribute vec2 position;
attribute vec2 texcoord;
attribute float opacity;
varying vec2 uv;
varying float alpha;

void main() {
  // Frame the head and torso of the bundled full-body model.
  gl_Position = vec4((position - vec2(0.012, -0.365)) * vec2(2.8, -2.8), 0.0, 1.0);
  uv = texcoord;
  alpha = opacity;
}
`;

const fragmentSource = `
precision mediump float;
uniform sampler2D atlas;
uniform sampler2D mask;
uniform float inverseSize;
uniform int pass;
varying vec2 uv;
varying float alpha;

void main() {
  vec4 color = texture2D(atlas, uv);
  if (pass == 3) {
    // Live2D masks use the source mesh's texture coverage, independent of its opacity.
    gl_FragColor = vec4(color.a);
    return;
  }
  float coverage = 1.0;
  if (pass != 0) {
    coverage = texture2D(mask, gl_FragCoord.xy * inverseSize).a;
    if (pass == 2) coverage = 1.0 - coverage;
  }
  gl_FragColor = color * (alpha * coverage);
}
`;

function compileShader(gl, type, source) {
  const shader = gl.createShader(type);
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
    throw new Error('The desktop pet shader could not be compiled.');
  }
  return shader;
}

function texture(gl) {
  const result = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, result);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  return result;
}

export function createRenderer(canvas, image) {
  const gl = canvas.getContext('webgl', { alpha: true, antialias: true });
  if (!gl) throw new Error('WebGL is unavailable.');

  const program = gl.createProgram();
  const vertex = compileShader(gl, gl.VERTEX_SHADER, vertexSource);
  const fragment = compileShader(gl, gl.FRAGMENT_SHADER, fragmentSource);
  gl.attachShader(program, vertex);
  gl.attachShader(program, fragment);
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    throw new Error('The desktop pet renderer could not be linked.');
  }
  gl.deleteShader(vertex);
  gl.deleteShader(fragment);
  gl.useProgram(program);

  const buffer = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
  const stride = 5;
  for (const [name, count, offset] of [['position', 2, 0], ['texcoord', 2, 2], ['opacity', 1, 4]]) {
    const attribute = gl.getAttribLocation(program, name);
    gl.enableVertexAttribArray(attribute);
    gl.vertexAttribPointer(attribute, count, gl.FLOAT, false, stride * 4, offset * 4);
  }

  texture(gl);
  gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, image);
  gl.uniform1i(gl.getUniformLocation(program, 'atlas'), 0);
  gl.activeTexture(gl.TEXTURE1);
  const maskTexture = texture(gl);
  const unmasked = texture(gl);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array([255, 255, 255, 255]));
  gl.uniform1i(gl.getUniformLocation(program, 'mask'), 1);
  const pass = gl.getUniformLocation(program, 'pass');
  const inverseSize = gl.getUniformLocation(program, 'inverseSize');
  const maskBuffer = gl.createFramebuffer();
  gl.bindFramebuffer(gl.FRAMEBUFFER, maskBuffer);
  gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, maskTexture, 0);
  gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  gl.enable(gl.BLEND);
  let previousSize = 0;

  return (vertices, draws) => {
    const scale = Math.min(window.devicePixelRatio || 1, 2);
    const size = Math.max(1, Math.round(canvas.parentElement.clientWidth * scale));
    if (previousSize !== size) {
      canvas.width = canvas.height = size;
      gl.bindTexture(gl.TEXTURE_2D, maskTexture);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, size, size, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.bindFramebuffer(gl.FRAMEBUFFER, maskBuffer);
      if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
        throw new Error('The desktop pet mask could not be prepared.');
      }
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.uniform1f(inverseSize, 1 / size);
      previousSize = size;
    }
    gl.viewport(0, 0, size, size);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.bufferData(gl.ARRAY_BUFFER, vertices, gl.DYNAMIC_DRAW);
    let maskFirst = -1, maskCount = -1;
    for (let index = 0; index < draws.length; index += 6) {
      const [first, count, clipFirst, clipCount, maskMode, blend] = draws.subarray(index, index + 6);
      if (maskMode && (clipFirst !== maskFirst || clipCount !== maskCount)) {
        gl.bindTexture(gl.TEXTURE_2D, unmasked);
        gl.bindFramebuffer(gl.FRAMEBUFFER, maskBuffer);
        gl.clear(gl.COLOR_BUFFER_BIT);
        gl.uniform1i(pass, 3);
        gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
        gl.drawArrays(gl.TRIANGLES, clipFirst, clipCount);
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.bindTexture(gl.TEXTURE_2D, maskTexture);
        maskFirst = clipFirst;
        maskCount = clipCount;
      }
      gl.uniform1i(pass, maskMode);
      if (blend === 1) gl.blendFuncSeparate(gl.ONE, gl.ONE, gl.ZERO, gl.ONE);
      else if (blend === 2) gl.blendFuncSeparate(gl.DST_COLOR, gl.ONE_MINUS_SRC_ALPHA, gl.ZERO, gl.ONE);
      else gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      gl.drawArrays(gl.TRIANGLES, first, count);
    }
  };
}
