/* EduForce voksel sahnasi: mayda kublar uchib kelib shakl yasaydi (belgi, kalendar, ustunlar, xabar).
   Kutubxonasiz WebGL. Ishlatish: const v = EduVoxels(canvas, {shapes: ['belgi']}); v.go(1.5); */
(function () {
  'use strict';

  const INK = [0.86, 0.91, 1.0], BLUE = [0.16, 0.42, 0.98], SKY = [0.50, 0.70, 1.0],
        DIM = [0.13, 0.20, 0.36], RED = [0.93, 0.36, 0.36];

  // Har bir shakl: [x, y, z, o'lcham, rang] kataklar ro'yxati, taxminan -1..1 oralig'ida
  const SHAPES = {
    belgi() {
      const out = [], s = 3.2, k = 1 / 46;
      const inside = (x, y) => (y >= 10 && y < 29 && x >= 14 && x < 86) || (y >= 29 && y < 41 && x >= 14 && x < 34) ||
        (y >= 41 && y < 59 && x >= 14 && x < 74) || (y >= 59 && y < 90 && x >= 14 && x < 34);
      const under = (x, y) => y >= 71 && y < 90 && x >= 41 && x < 86;
      for (let y = 10 + s / 2; y < 90; y += s) for (let x = 14 + s / 2; x < 86; x += s) {
        const a = inside(x, y), b = under(x, y);
        if (!a && !b) continue;
        for (let z = 0; z < 4; z++) out.push([(x - 50) * k, (50 - y) * k, (z - 1.5) * s * k, s * k * 0.46, b ? BLUE : INK]);
      }
      return out;
    },
    kalendar() {
      // 30 kunlik oy; 16-kundan boshlab o'qilgan kunlar yonib turadi
      const out = [], s = 0.052;
      for (let d = 1; d <= 30; d++) {
        const c = (d - 1) % 6, r = Math.floor((d - 1) / 6), on = d >= 16;
        for (let i = 0; i < 6; i++) for (let j = 0; j < 5; j++) for (let z = 0; z < (on ? 2 : 1); z++) {
          out.push([(c - 2.5) * 0.375 + (i - 2.5) * s, (2 - r) * 0.33 + (j - 2) * s, (on ? 0.1 : -0.08) + z * s, s * 0.46, on ? (z ? SKY : BLUE) : DIM]);
        }
      }
      return out;
    },
    ustunlar() {
      // 6 oy: tushum (ko'k) va xarajat (och)
      const out = [], s = 0.066, inc = [8, 11, 10, 15, 18, 23], exp = [6, 7, 7, 9, 9, 11];
      for (let m = 0; m < 6; m++) for (let b = 0; b < 2; b++) {
        const h = (b ? exp : inc)[m];
        for (let y = 0; y < h; y++) for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++) {
          out.push([(m - 2.5) * 0.36 + (i - 1) * s + (b ? 0.03 : -0.03), -0.8 + y * s, (b ? -0.24 : 0.12) + (j - 1) * s, s * 0.46, b ? INK : (y === h - 1 ? SKY : BLUE)]);
        }
      }
      return out;
    },
    xabar() {
      // Xabar pufakchasi, ichida tasdiq belgisi
      const out = [], s = 0.068;
      for (let y = -9; y <= 12; y++) for (let x = -14; x <= 14; x++) {
        const cx = Math.max(Math.abs(x) - 10, 0), cy = Math.max(Math.abs(y - 3) - 5, 0);
        const body = cx * cx + cy * cy <= 17 && y >= -6, tail = y < -5 && x >= -10 && x <= -10 + (y + 9) * 1.6 + 1;
        if (!body && !tail) continue;
        const d1 = Math.abs((x + 3.4) + (y - 0.6)) < 1.7 && x >= -6 && x <= -2, d2 = Math.abs((x + 1.2) - (y + 1.4)) < 1.7 && x >= -2 && x <= 6;
        const tick = d1 || d2;
        for (let z = 0; z < (tick ? 3 : 2); z++) out.push([x * s, y * s - 0.1, z * s - 0.1, s * 0.46, tick && z === 2 ? INK : BLUE]);
      }
      return out;
    },
    tarqoq(n) {
      const out = [];
      for (let i = 0; i < n; i++) {
        const a = Math.random() * 6.283, r = 0.5 + Math.pow(Math.random(), 0.6) * 1.9;
        out.push([Math.cos(a) * r * 1.15, (Math.random() - 0.5) * 2.9, Math.sin(a) * r * 0.8, 0.012 + Math.random() * 0.022,
          Math.random() < 0.09 ? RED : Math.random() < 0.5 ? SKY : DIM]);
      }
      return out;
    },
  };

  const VS = `
  attribute vec3 aP, aN; attribute vec4 iA, iB; attribute vec3 cA, cB; attribute float iR;
  uniform mat3 uR; uniform float uT, uTime, uLoose; uniform vec2 uOff, uPtr; uniform float uZoom, uAsp;
  varying vec3 vC; varying vec3 vN; varying float vD;
  mat3 rot(float a, float b){ float c=cos(a),s=sin(a),d=cos(b),e=sin(b); return mat3(c,0.,-s, 0.,1.,0., s,0.,c)*mat3(1.,0.,0., 0.,d,e, 0.,-e,d); }
  void main(){
    float t = clamp(uT*1.55 - iR*0.55, 0., 1.); t = t*t*(3.-2.*t);
    float fly = sin(t*3.14159);
    vec3 p = mix(iA.xyz, iB.xyz, t);
    float ang = iR*6.283*7.;
    p += vec3(cos(ang), sin(ang*1.7), sin(ang)) * fly * (0.16 + 0.3*iR);
    p += vec3(sin(uTime*.5+ang), cos(uTime*.42+ang*1.3), sin(uTime*.36+ang*.7)) * 0.05 * uLoose;
    vec2 d = p.xy - uPtr; float push = exp(-dot(d,d)*9.);
    p += vec3(d*0.55, 0.42) * push * (0.35 + 0.65*iR);
    float s = mix(iA.w, iB.w, t);
    mat3 q = rot((fly + uLoose*.6)*(ang + uTime*.4) + push*iR*1.6, (fly + uLoose*.6)*ang*.6 + push*iR);
    vec3 w = uR * (q*aP*s + p);
    vN = uR * q * aN; vC = mix(cA, cB, t) * (1. + fly*.35 + push*.45);
    float z = 4.6 - w.z; vD = z;
    gl_Position = vec4(w.x*uZoom/uAsp + uOff.x*z, w.y*uZoom + uOff.y*z, (z-1.)/9.*2.*z - z, z);
  }`;
  const FS = `
  precision mediump float; varying vec3 vC; varying vec3 vN; varying float vD;
  void main(){
    vec3 n = normalize(vN);
    float key = max(dot(n, normalize(vec3(-.3,.62,.8))),0.), fill = max(dot(n, normalize(vec3(.8,-.1,.35))),0.);
    vec3 c = vC * (.42 + .74*key + .26*fill) + vec3(.10,.22,.55)*pow(1.-max(n.z,0.),2.)*.42;
    float fog = clamp((vD-3.6)/4.2, 0., .8);
    gl_FragColor = vec4(mix(c, vec3(.045,.08,.165), fog), 1.);
  }`;

  function cube() {
    const v = [], F = [[0, 1, 2], [1, 2, 0], [2, 0, 1]];
    for (const [a, b, c] of F) for (const s of [1, -1]) {
      const n = [0, 0, 0]; n[a] = s;
      const P = (u, w) => { const p = [0, 0, 0]; p[a] = s; p[b] = u; p[c] = w; return p; };
      const q = [P(-1, -1), P(1, -1), P(1, 1), P(-1, 1)];
      for (const i of s > 0 ? [0, 1, 2, 0, 2, 3] : [0, 2, 1, 0, 3, 2]) v.push(...q[i], ...n);
    }
    return new Float32Array(v);
  }

  window.EduVoxels = function (canvas, opt) {
    const gl = canvas.getContext('webgl', { alpha: true, antialias: true, powerPreference: 'low-power' });
    const ext = gl && gl.getExtension('ANGLE_instanced_arrays');
    if (!ext) { canvas.classList.add('no-gl'); return null; }
    const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const names = opt.shapes, cells = names.map((n) => (n === 'tarqoq' ? null : SHAPES[n]()));
    const N = Math.max(900, ...cells.map((c) => (c ? c.length : 0)));

    const sh = (type, src) => {
      const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
      return s;
    };
    const pr = gl.createProgram();
    gl.attachShader(pr, sh(gl.VERTEX_SHADER, VS)); gl.attachShader(pr, sh(gl.FRAGMENT_SHADER, FS));
    gl.linkProgram(pr); gl.useProgram(pr);
    const A = {}, U = {};
    for (const n of ['aP', 'aN', 'iA', 'iB', 'cA', 'cB', 'iR']) { A[n] = gl.getAttribLocation(pr, n); gl.enableVertexAttribArray(A[n]); }
    for (const n of ['uR', 'uT', 'uTime', 'uLoose', 'uOff', 'uPtr', 'uZoom', 'uAsp']) U[n] = gl.getUniformLocation(pr, n);
    const buf = (data) => { const b = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW); return b; };
    const ptr = (loc, size, stride, off, div) => { gl.vertexAttribPointer(loc, size, gl.FLOAT, false, stride, off); ext.vertexAttribDivisorANGLE(loc, div); };

    buf(cube()); ptr(A.aP, 3, 24, 0, 0); ptr(A.aN, 3, 24, 12, 0);
    const rnd = new Float32Array(N).map(() => Math.random());
    buf(rnd); ptr(A.iR, 1, 4, 0, 1);

    const pack = (list) => {
      // Chapdan o'ngga tartiblangani uchun kublar bir-birining ustidan emas, oqim bo'lib uchadi
      const src = list.map((c) => [c, c[0] + (Math.random() - 0.5) * 0.7]).sort((a, b) => a[1] - b[1]).map((c) => c[0]);
      const d = new Float32Array(N * 7);
      for (let i = 0; i < N; i++) {
        const f = (i * src.length) / N, k = Math.floor(f), c = src[k];
        const dup = i > 0 && Math.floor(((i - 1) * src.length) / N) === k;
        d.set([c[0], c[1], c[2], dup ? 0 : c[3], c[4][0], c[4][1], c[4][2]], i * 7);
      }
      return buf(d);
    };
    const bufs = cells.map((c) => pack(c || SHAPES.tarqoq(N)));
    const intro = pack(SHAPES.tarqoq(N));
    const loose = names.map((n) => (n === 'tarqoq' ? 1 : 0));

    let pos = 0, tgt = 0, born = 0, vis = true, raf = 0, last = 0;
    let px = 9, py = 9, tx = 0, ty = 0, rx = 0, ry = 0, asp = 1;
    const place = opt.place || (() => ({ x: 0, y: 0, zoom: 2.4 }));

    function size() {
      const r = canvas.getBoundingClientRect(), dpr = Math.min(devicePixelRatio || 1, r.width < 700 ? 1.6 : 1.75);
      canvas.width = Math.max(1, r.width * dpr); canvas.height = Math.max(1, r.height * dpr);
      asp = canvas.width / canvas.height; gl.viewport(0, 0, canvas.width, canvas.height);
      if (still) draw(performance.now());
    }
    function bind(b, p, c) {
      gl.bindBuffer(gl.ARRAY_BUFFER, b); ptr(p, 4, 28, 0, 1); ptr(c, 3, 28, 16, 1);
    }
    function draw(now) {
      const dt = Math.min((now - last) / 1000, 0.05) || 0.016; last = now;
      if (!born) born = now;
      pos = still ? Math.round(tgt) : pos + (tgt - pos) * (1 - Math.exp(-dt * 9));
      const time = still ? 0 : (now - born) / 1000, enter = still ? 1 : Math.min(time / 2.1, 1);
      let i = Math.min(Math.floor(pos), names.length - 1), t = pos - i, from, to, l;
      if (enter < 1 && pos < 0.02) { from = intro; to = bufs[0]; t = 1 - Math.pow(1 - enter, 2); l = 1 - t; i = 0; }
      else { from = bufs[i]; to = bufs[Math.min(i + 1, names.length - 1)]; l = loose[i] * (1 - t) + (loose[i + 1] || 0) * t; }
      bind(from, A.iA, A.cA); bind(to, A.iB, A.cB);

      rx += (tx - rx) * 0.06; ry += (ty - ry) * 0.06;
      const a = -0.42 + rx * 0.5 + (still ? 0 : Math.sin(time * 0.35) * 0.12), b = 0.2 + ry * 0.28;
      const ca = Math.cos(a), sa = Math.sin(a), cb = Math.cos(b), sb = Math.sin(b);
      gl.uniformMatrix3fv(U.uR, false, [ca, sb * sa, -cb * sa, 0, cb, sb, sa, -sb * ca, cb * ca]);
      const pl = place(pos, asp);
      gl.uniform1f(U.uT, t); gl.uniform1f(U.uTime, time); gl.uniform1f(U.uLoose, l);
      gl.uniform2f(U.uOff, pl.x, pl.y); gl.uniform1f(U.uZoom, pl.zoom); gl.uniform1f(U.uAsp, asp);
      gl.uniform2f(U.uPtr, px === 9 ? 9 : ((px - pl.x) * asp * 4.6) / pl.zoom, px === 9 ? 9 : ((py - pl.y) * 4.6) / pl.zoom);
      gl.enable(gl.DEPTH_TEST); gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      ext.drawArraysInstancedANGLE(gl.TRIANGLES, 0, 36, N);
    }
    function loop(now) { raf = 0; draw(now); if (vis && !document.hidden) raf = requestAnimationFrame(loop); }
    const wake = () => { if (!still && !raf && vis && !document.hidden) raf = requestAnimationFrame(loop); };

    new ResizeObserver(size).observe(canvas); size();
    new IntersectionObserver((e) => { vis = e[0].isIntersecting; wake(); }).observe(canvas);
    document.addEventListener('visibilitychange', wake);
    canvas.addEventListener('webglcontextlost', () => { canvas.classList.add('no-gl'); vis = false; });
    if (!still && matchMedia('(hover: hover)').matches) {
      addEventListener('pointermove', (e) => {
        const r = canvas.getBoundingClientRect();
        px = ((e.clientX - r.left) / r.width) * 2 - 1; py = 1 - ((e.clientY - r.top) / r.height) * 2;
        tx = Math.max(-1, Math.min(1, px)); ty = Math.max(-1, Math.min(1, -py));
      }, { passive: true });
    }
    if (still) draw(performance.now()); else wake();
    return { go(p) { tgt = Math.max(0, Math.min(names.length - 1, p)); if (still) draw(performance.now()); }, jump(p) { pos = tgt = p; }, get pos() { return pos; } };
  };
})();
