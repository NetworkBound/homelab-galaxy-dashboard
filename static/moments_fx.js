/* ============================================================================
   moments_fx.js - real events as astronomy on the wall

   The server (moments.py) turns deltas of the data it already polls
   into rate-limited MOMENTS (docs/contracts.md). This file only draws them; it never
   makes one up (no demo, no random event: every sprite here is a moment the
   server sent, or the wake's own core flash).

   SOURCE
     GET /api/moments every 2 s while the wall is awake: `recent` (new ids play
     once), and at a wake `replay` (what happened while the room was empty).
     Not the /api/moments/stream SSE: the wall already holds five
     EventSources (pulse, presence, threats, takeover, mode) and Chrome allows
     six connections per host on HTTP/1.1 - a sixth stream would leave no
     connection for any fetch, which froze the page once before (index.html,
     connectPulse). A 2 s poll is well inside "on screen within 1 bar".

   DRAW (pooled: three sprite slots built once, disposed only on unload)
     Each slot is one camera-facing quad with a ShaderMaterial that samples the
     kind's v3 flipbook (manifest v3.fx, 1k LOD on the wall) by frame index and
     adds rgb * a (straight alpha = the light). The quad is
     anchored at a WORLD point and projected in the vertex shader with the
     camera the frame is drawn through, so it never lags the scene; its size is
     a fraction of the frame height (tier 1: 20 %, tier 2: <= 6 %, tier 3: 1 %).
     Atlases load on first use (VRAM only for kinds that happened; all of them
     together are 14.5 MiB). Additive, no depth test, render order on top.

   VISUALS
     alert      supernova on the host's body / star          tier 1
     warn       flare on the limb (anchor bottom centre)      tier 1
     ban        red ring at the country's ring segment         tier 1
     visitor    comet from the country's side into Websites    tier 2
     backup     ring pulse through the node's galaxy (green <= 35 %); failed: red flare
     recover    small green ring on the body
     spike      warp streaks along the lane
     device     ignition at the body
     ping       a tiny meteor spark on the system (tier 3, no story)
     storm      a red ring on the Internet edge

   DIRECTOR
     tier 1: on screen -> the next beat; not on screen -> a 1-bar cutaway to the
             target's stop on the next leg (NETSCENE.cut; at most one per 30 s),
             it plays on arrival; otherwise it waits for the target (<= 60 s).
     tier 2: only when on screen (or at its system's next visit), else dropped
             after 60 s.  tier 3: on screen now or never.
     <= 3 sprites at once (the slots). Nothing plays while the room is empty.

   WAKE: MOMENTS.flash(pos) = supernova frames 0-3 at half the tier-1 size
   on the current stop's core; MOMENTS.replayStart() = up to 4 replay moments,
   one bar each - in place when every target is on screen, else after a
   cutaway to the overview. Returns the bars it holds the wake for.

   PUBLISHED
     NETSCENE.moment = {id, kind, tier, t0 (epoch s), dur (s), rgb, dir, text,
       replay, age_s} while a moment plays (one bar), else null - lightsync
       puts it in lightstate v14 and the TV plays it in sync.
       dir: -1 = inbound (toward the hub: visitor, ban),
       +1 = outbound / along the lane.
     window 'nb:moment' CustomEvent {detail: that object} at each start, for the
       story line (story.js: the text is already final).
     window.MOMENTS.stats() for QA.
   ?moments=off disables the file (A/B).
   ========================================================================== */
(function () {
  'use strict';
  var THREE = window.THREE;
  if (!THREE || /[?&]moments=off/.test(location.search)) return;

  var POLL_MS = 2000, STALE_S = 20, MAX_Q = 32, SLOTS = 3, CUT_GAP = 30, WAIT_S = 60, REPLAY_MAX = 4;
  var SZ = { 1: 0.20, 2: 0.05, 3: 0.012 };
  var GREEN = [0.65, 1.0, 0.72], RED = [1.0, 0.36, 0.30];   // ring tints (green <= 35 % off white after the mix)
  function mix3(a, k) { return [1 + (a[0] - 1) * k, 1 + (a[1] - 1) * k, 1 + (a[2] - 1) * k]; }
  var KIND = {
    alert:      { fx: 'supernova', place: 'body', rgb: [255, 64, 56], dir: 1, k: 1.8 },
    warn:       { fx: 'flare', place: 'limb', rgb: [255, 170, 48], dir: 1, k: 2.0, sz: 0.85 },
    ban:        { fx: 'shockwave', place: 'beacon', col: RED, rgb: [255, 40, 40], dir: -1, k: 2.3, sz: 0.75 },
    visitor:    { fx: 'comet', place: 'comet', rgb: [255, 246, 228], dir: -1, k: 2.2 },
    backup:     { fx: 'shockwave', place: 'body', col: mix3(GREEN, 0.35 / 0.35), rgb: [70, 220, 120], dir: 1, k: 2.3 },
    recover:    { fx: 'shockwave', place: 'body', col: GREEN, rgb: [70, 220, 120], dir: 1, k: 2.2, sz: 0.7 },
    spike:      { fx: 'warp', place: 'lane', rgb: [140, 200, 255], dir: 1, k: 2.5 },
    device:     { fx: 'ignition', place: 'body', rgb: [220, 232, 255], dir: 1, k: 2.0, sz: 0.9 },
    ping:       { fx: 'comet', place: 'spark', rgb: [0, 0, 0], dir: -1, k: 2.9 },
    storm:      { fx: 'shockwave', place: 'body', col: RED, rgb: [255, 40, 40], dir: -1, k: 2.5 }
  };
  var COLOR_RGB = { alert: [255, 64, 56], warn: [255, 170, 48], ok: [70, 220, 120], info: [200, 220, 255] };
  /* each kind's own stop when it is off screen (asp:* keys from /api/tour, or a system stop) */
  var HOME = { ban: ['asp:security', 'wan'], storm: ['asp:security', 'wan'], visitor: ['asp:web', 'wan'] };

  var M = { fx: null, tex: {}, loading: {}, slots: [], q: [], seen: {}, seenN: [], lastCut: -1e9, now: 0, srvSkew: 0,
            st: { got: 0, played: 0, dropped: 0, cut: 0, replayed: 0, maxConc: 0, byKind: {}, log: [], flash: 0, errors: 0 },
            replay: null, replayAt: 0, group: null, NS: null, pollT: 0, inflight: false };
  var _v = new THREE.Vector3(), _w = new THREE.Vector3(), _a = new THREE.Vector3(), _b = new THREE.Vector3();

  /* ---------------- the sprite material (one program, three instances) ---------------- */
  var VS = [
    'uniform vec3 uPos; uniform vec3 uDir; uniform float uRotOn; uniform float uRot;',
    'uniform vec2 uSize; uniform vec2 uOff; uniform vec2 uRes;',
    'varying vec2 vUv;',
    'void main(){',
    '  vec4 c = projectionMatrix * viewMatrix * vec4(uPos, 1.0);',
    '  vUv = uv;',
    '  if (c.w <= 0.0) { gl_Position = vec4(2.0, 2.0, 2.0, 1.0); return; }',
    '  float ang = uRot;',
    '  if (uRotOn > 0.5) {',
    '    vec4 d = projectionMatrix * viewMatrix * vec4(uDir, 1.0);',
    '    vec2 dd = (d.xy / max(d.w, 1e-4) - c.xy / c.w) * uRes;',
    '    if (d.w > 0.0 && dot(dd, dd) > 1e-6) ang = atan(dd.y, dd.x) + uRot;',
    '  }',
    '  vec2 q = position.xy * uSize + uOff;',
    '  vec2 r = vec2(cos(ang) * q.x - sin(ang) * q.y, sin(ang) * q.x + cos(ang) * q.y);',
    '  c.xy += r / (0.5 * uRes) * c.w;',
    '  gl_Position = c;',
    '}'].join('\n');
  var FS = [
    'uniform sampler2D uMap; uniform vec2 uGrid; uniform float uFrame; uniform float uK; uniform vec3 uCol;',
    'uniform float uLoopU; uniform float uScroll;',
    'varying vec2 vUv;',
    'void main(){',
    '  float col = mod(uFrame, uGrid.x), row = floor(uFrame / uGrid.x);',
    '  float u = uLoopU > 0.5 ? fract(vUv.x + uScroll) : vUv.x;',
    '  vec2 t = vec2((col + u) / uGrid.x, 1.0 - (row + 1.0 - vUv.y) / uGrid.y);',
    '  vec4 s = texture2D(uMap, t);',
    /* straight alpha: the light is rgb * a; the edge taper keeps a looping strip from a hard end */
    '  float edge = uLoopU > 0.5 ? smoothstep(0.0, 0.12, vUv.x) * smoothstep(1.0, 0.88, vUv.x) : 1.0;',
    '  gl_FragColor = vec4(s.rgb * s.a * uCol * uK * edge, 1.0);',
    '}'].join('\n');

  function makeSlot(i) {
    var mat = new THREE.ShaderMaterial({
      uniforms: { uPos: { value: new THREE.Vector3() }, uDir: { value: new THREE.Vector3() }, uRotOn: { value: 0 }, uRot: { value: 0 },
                  uSize: { value: new THREE.Vector2(1, 1) }, uOff: { value: new THREE.Vector2() }, uRes: { value: new THREE.Vector2(1920, 1080) },
                  uMap: { value: null }, uGrid: { value: new THREE.Vector2(1, 1) }, uFrame: { value: 0 }, uK: { value: 0 },
                  uCol: { value: new THREE.Vector3(1, 1, 1) }, uLoopU: { value: 0 }, uScroll: { value: 0 } },
      vertexShader: VS, fragmentShader: FS, transparent: true, depthTest: false, depthWrite: false, fog: false,
      blending: THREE.CustomBlending, blendEquation: THREE.AddEquation, blendSrc: THREE.OneFactor, blendDst: THREE.OneFactor,
      blendSrcAlpha: THREE.ZeroFactor, blendDstAlpha: THREE.OneFactor
    });
    var mesh = new THREE.Mesh(M.geo, mat);
    mesh.frustumCulled = false; mesh.visible = false; mesh.renderOrder = 60 + i; mesh.userData.bg = true;
    mesh.raycast = function () { };
    return { i: i, mesh: mesh, mat: mat, u: mat.uniforms, busy: false, job: null };
  }
  function ensureGroup() {
    if (M.group || !window.scene) return !!M.group;
    M.geo = new THREE.PlaneGeometry(1, 1);
    M.group = new THREE.Group(); M.group.name = 'moments_fx'; M.group.userData.bg = true;
    for (var i = 0; i < SLOTS; i++) { var s = makeSlot(i); M.slots.push(s); M.group.add(s.mesh); }
    window.scene.add(M.group);
    return true;
  }

  /* ---------------- assets (manifest v3, 1k LOD) ---------------- */
  function fxSpec(name) { return M.fx && M.fx[name] && M.fx[name].lods ? M.fx[name] : null; }
  function texFor(name) {
    if (M.tex[name]) return M.tex[name];
    var f = fxSpec(name); if (!f || M.loading[name]) return null;
    var lod = f.lods['1k'] || f.lods['2k']; if (!lod || !lod.file) return null;
    M.loading[name] = true;
    new THREE.TextureLoader().load('/static/assets/galaxy2/' + lod.file, function (t) {
      t.encoding = THREE.LinearEncoding; t.generateMipmaps = false; t.minFilter = t.magFilter = THREE.LinearFilter;
      t.wrapS = t.wrapT = THREE.ClampToEdgeWrapping; M.tex[name] = t;
    }, undefined, function () { M.st.errors++; });
    return null;
  }
  function boot(tries) {
    var G = window.NB_G2MAN;
    if (G === undefined) { if (tries < 240) setTimeout(function () { boot(tries + 1); }, 500); return; }
    M.fx = G && G.v3 && G.v3.fx || null;
    if (M.fx) texFor('supernova');                    // the wake's flash must be ready before the first wake
  }

  /* ---------------- where a moment happens ---------------- */
  function uni() { var NS = window.NETSCENE; return NS && NS.U && NS.U.active ? NS.U : null; }
  function sysHub(sid, out) {
    var NS = window.NETSCENE, U = uni(); if (!NS || !sid) return null;
    if (sid.indexOf('sys:') !== 0) sid = 'sys:' + sid;
    var sy = U && U.sysById ? U.sysById[sid] : null, n = sy ? NS.byId[sy.anchor] : null;
    if (!n) return null;
    return out.set(n._cx !== undefined ? n._cx : n._x, n._cy !== undefined ? n._cy : n._y, n._cz !== undefined ? n._cz : n._z);
  }
  function nodePos(id, out) {
    var NS = window.NETSCENE; if (!NS || !id) return null;
    var w = window.NETUNI && NETUNI.worldOf ? NETUNI.worldOf(id) : null;
    if (w) return out.set(w[0], w[1], w[2]);
    var n = NS.byId[id]; if (n && n._x !== undefined) return out.set(n._cx !== undefined ? n._cx : n._x, n._cy !== undefined ? n._cy : n._y, n._cz !== undefined ? n._cz : n._z);
    var U = uni(), b = U && U.byTopo ? U.byTopo[id] : null;
    if (b && window.NETUNI && NETUNI.worldOf) { w = NETUNI.worldOf(b.id); if (w) return out.set(w[0], w[1], w[2]); }
    return null;
  }
  function wanPos(out) { var NS = window.NETSCENE, w = NS && NS.byId && NS.byId.wan; return w ? out.set(w._cx !== undefined ? w._cx : w._x, w._cy !== undefined ? w._cy : w._y, w._cz !== undefined ? w._cz : w._z) : null; }
  /* the anchor of a moment: its body, else its system's core, else the kind's home */
  function anchorOf(m, out) {
    var tg = m.target || {}, k = m.kind;
    if (tg.node && nodePos(tg.node, out)) return out;
    if (tg.sys && sysHub(tg.sys, out)) return out;
    if (k === 'ban' && tg.cc && window.NETEXO && NETEXO.ccPos && NETEXO.ccPos(tg.cc, out)) return out;
    if (k === 'ban' || k === 'storm' || k === 'visitor') return wanPos(out);
    if (tg.lane) { var L = laneArc(tg.lane); if (L) return out.copy(L[1]); }
    return null;
  }
  function laneArc(lane) {
    var NS = window.NETSCENE, p = String(lane || '').split('>');
    if (p.length !== 2) return null;
    var a = p[0].indexOf('sys:') === 0 ? p[0] : 'sys:' + p[0], b = p[1].indexOf('sys:') === 0 ? p[1] : 'sys:' + p[1];
    var arc = NS && NS.T && NS.T.arc ? NS.T.arc(a, b) : null;
    if (arc) return arc;
    var A = sysHub(a, new THREE.Vector3()), B = sysHub(b, new THREE.Vector3());
    if (!A && /internet|wan/.test(a)) A = wanPos(new THREE.Vector3());
    if (!B && /internet|wan/.test(b)) B = wanPos(new THREE.Vector3());
    if (!A || !B) return null;
    var mid = A.clone().lerp(B, 0.5); mid.y += 0.15 * A.distanceTo(B);
    return [A, mid, B];
  }
  /* on screen: in front of the camera and inside the frame (4 % margin) */
  var _s = [0, 0, 0];
  function onScreen(p) {
    var NS = window.NETSCENE; if (!NS || !NS.screenOf || !p) return false;
    NS.screenOf(p, _s);
    return !!_s[2] && _s[0] > 0.04 && _s[0] < 0.96 && _s[1] > 0.06 && _s[1] < 0.94;
  }
  /* the tour stop that shows a moment's target */
  function stopFor(m) {
    var NS = window.NETSCENE, TR = NS && NS.tour; if (!TR || !TR.stops) return -1;
    var S = TR.stops, tg = m.target || {}, i, keys = (HOME[m.kind] || []).slice();
    var sid = tg.sys ? (tg.sys.indexOf('sys:') === 0 ? tg.sys : 'sys:' + tg.sys) : null;
    if (tg.lane && !sid) { var lp = String(tg.lane).split('>')[0]; sid = lp.indexOf('sys:') === 0 ? lp : 'sys:' + lp; }
    if (keys.length) for (var k = 0; k < keys.length; k++) for (i = 0; i < S.length; i++) if (S[i].key === keys[k] || (keys[k].indexOf('sys:') === 0 && S[i].sysId === keys[k] && S[i].key.indexOf('blk:') !== 0)) return i;
    if (sid) {
      for (i = 0; i < S.length; i++) if (S[i].sysId === sid && !S[i].aspect && S[i].key.indexOf('blk:') !== 0 && !S[i].stream) return i;
      for (i = 0; i < S.length; i++) if (S[i].sysId === sid) return i;
    }
    for (i = 0; i < S.length; i++) if (!S[i].list) return i;                 // the overview shows everything
    return -1;
  }
  function overviewIdx() { var TR = window.NETSCENE && NETSCENE.tour; if (!TR) return -1; for (var i = 0; i < TR.stops.length; i++) if (!TR.stops[i].list && !TR.stops[i].stream) return i; return -1; }

  /* ---------------- playing ---------------- */
  function rgbOf(m, K) {
    if (m.kind === 'backup' && (m.color === 'alert' || (m.sev || 0) >= 4)) return COLOR_RGB.alert;
    return K.rgb && K.rgb[0] + K.rgb[1] + K.rgb[2] > 0 ? K.rgb : (COLOR_RGB[m.color] || COLOR_RGB.info);
  }
  function freeSlot() { for (var i = 0; i < M.slots.length; i++) if (!M.slots[i].busy) return M.slots[i]; return null; }
  function busyN() { var n = 0; for (var i = 0; i < M.slots.length; i++) if (M.slots[i].busy) n++; return n; }
  function hash(s) { var h = 2166136261; s = String(s || ''); for (var i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); } return (h >>> 0) / 4294967296; }

  /* start a job on a slot: kind visual + where (anchor, path) */
  function start(m, t, opt) {
    opt = opt || {};
    var NS = window.NETSCENE, K = KIND[m.kind]; if (!K || !NS) return false;
    var fxn = K.fx;
    if (m.kind === 'backup' && (m.color === 'alert' || (m.sev || 0) >= 4)) fxn = 'flare';      // a failed backup flares red
    var tex = texFor(fxn), f = fxSpec(fxn);
    if (!tex || !f) return false;                                     // still loading: the director retries
    var slot = opt.slot || freeSlot(); if (!slot) return false;
    var anc = opt.anc ? opt.anc.clone() : anchorOf(m, new THREE.Vector3()); if (!anc) return false;
    var tier = m.tier || 1, H = window.innerHeight, cw = f.cell_px_2k ? f.cell_px_2k[0] : 256, ch = f.cell_px_2k ? f.cell_px_2k[1] : 256;
    var hFrac = (opt.size || SZ[tier] || 0.05) * (opt.size ? 1 : (K.sz || 1));
    if (K.fx === 'comet' && tier === 2) hFrac = 0.04;
    if (K.fx === 'warp') hFrac = Math.min(hFrac, 0.03);
    var j = { m: m, kind: m.kind, fx: fxn, f: f, t0: t, tex: tex, anc: anc, hPx: hFrac * H, aspect: cw / ch, tier: tier,
              col: (m.kind === 'backup' && fxn === 'flare') ? RED : (K.col || [1, 1, 1]), k: K.k || 1, frames: f.frames || 1,
              fps: /30/.test(f.playback || '') ? 30 : 24, loop: /loop/.test(f.playback || ''), place: K.place, flash: !!opt.flash };
    j.dur = j.loop ? (opt.dur || NS.T_BAR || 1.6) : j.frames / j.fps;
    if (opt.frames) { j.frames = opt.frames; j.dur = opt.dur || 1.2; j.hold = true; }
    if (j.place === 'comet' || j.place === 'spark') {
      var from = new THREE.Vector3();
      if (m.target && m.target.cc && window.NETEXO && NETEXO.ccPos && NETEXO.ccPos(m.target.cc, from)) { /* the visitor's side of the sky */ }
      else {                                                           // from outside the hub, toward the anchor
        var w = wanPos(new THREE.Vector3()) || anc.clone().add(new THREE.Vector3(-300, 80, 0));
        from.copy(w).sub(anc); if (from.lengthSq() < 1) from.set(-1, 0.2, 0); from.normalize().multiplyScalar(j.place === 'spark' ? 40 : 260).add(anc);
        if (j.place === 'spark') { var a = hash(m.id) * 6.283; from.set(anc.x + 40 * Math.cos(a), anc.y + 18, anc.z + 40 * Math.sin(a)); }
      }
      j.from = from; j.mid = from.clone().lerp(anc, 0.5); j.mid.y += 0.18 * from.distanceTo(anc);
      j.dur = j.place === 'spark' ? 0.6 : (NS.T_BAR || 1.6);
      if (j.place === 'spark') j.hPx = Math.max(3, 0.012 * H);
    }
    if (j.place === 'lane') {
      var L = laneArc(m.target && m.target.lane);
      if (L) { j.arc = L; j.anc = L[1].clone(); }
      j.dur = NS.T_BAR || 1.6;
    }
    slot.busy = true; slot.job = j;
    var u = slot.u;
    u.uMap.value = tex; u.uGrid.value.set(f.cols || 1, f.rows || 1); u.uCol.value.fromArray(j.col);
    u.uLoopU.value = j.fx === 'warp' ? 1 : 0; u.uScroll.value = 0; u.uRotOn.value = 0; u.uRot.value = 0; u.uOff.value.set(0, 0);
    u.uSize.value.set(j.hPx * j.aspect, j.hPx); u.uPos.value.copy(j.anc); u.uK.value = 0;
    slot.mesh.visible = true;
    M.st.maxConc = Math.max(M.st.maxConc, busyN());
    if (!j.flash) {
      M.st.played++; M.st.byKind[m.kind] = (M.st.byKind[m.kind] || 0) + 1;
      if (m.replay) M.st.replayed++;
      publish(m, K, t, opt);
    }
    M.st.log.push({ id: m.id, kind: m.kind, tier: tier, at: Math.round(performance.now()), scene: +t.toFixed(3), replay: !!m.replay, flash: j.flash,
                    vis: onScreen(j.anc), via: opt.via || 'here', wait: opt.wait != null ? +opt.wait.toFixed(2) : null });
    if (M.st.log.length > 600) M.st.log.shift();
    return true;
  }
  function publish(m, K, t, opt) {
    var NS = window.NETSCENE, dur = NS.T_BAR || 1.6;
    var o = { id: m.id, kind: m.kind, tier: m.tier || 1, t0: Date.now() / 1000, dur: dur, rgb: rgbOf(m, K).slice(), dir: K.dir || 1,
              text: m.text || '', replay: !!m.replay, age_s: m.age_s != null ? m.age_s : null, target: m.target || null };
    if (m.tier === 3) { o.text = ''; }
    else { NS.moment = o; M.momentUntil = t + dur; }
    try { window.dispatchEvent(new CustomEvent('nb:moment', { detail: o })); } catch (e) { }
  }
  var _p = new THREE.Vector3();
  function bez(a, b, c, s, out) { var u = 1 - s; return out.set(u * u * a.x + 2 * u * s * b.x + s * s * c.x, u * u * a.y + 2 * u * s * b.y + s * s * c.y, u * u * a.z + 2 * u * s * b.z + s * s * c.z); }
  function drawSlot(s, t) {
    var j = s.job, u = s.u, e = t - j.t0;
    if (e >= j.dur || e < -0.05) { s.busy = false; s.job = null; s.mesh.visible = false; u.uK.value = 0; return; }
    u.uRes.value.set(window.innerWidth, window.innerHeight);
    var fr = j.loop ? Math.floor(e * j.fps) % j.frames : Math.min(j.frames - 1, Math.floor(e * j.fps));
    if (j.hold) fr = Math.min(j.frames - 1, Math.floor(e * j.fps));
    u.uFrame.value = fr;
    var env = 1;
    if (j.loop || j.hold || j.place === 'comet' || j.place === 'spark' || j.place === 'lane') env = Math.min(1, e / 0.08) * Math.min(1, (j.dur - e) / (j.hold ? 0.9 : 0.25));
    u.uK.value = j.k * Math.max(0, env);
    if (j.place === 'comet' || j.place === 'spark') {
      var s0 = Math.min(1, e / j.dur), se = s0 * s0 * (3 - 2 * s0);
      bez(j.from, j.mid, j.anc, se, _p); u.uPos.value.copy(_p);
      bez(j.from, j.mid, j.anc, Math.min(1, se + 0.03), _a); if (_a.distanceToSquared(_p) < 1e-6) _a.copy(_p).add(_b.subVectors(j.anc, j.from));
      u.uDir.value.copy(_a); u.uRotOn.value = 1;
      u.uOff.value.set(-(0.82 - 0.5) * j.hPx * j.aspect, 0);          // the head (u 0.82) rides the point
    } else if (j.place === 'lane' && j.arc) {
      bez(j.arc[0], j.arc[1], j.arc[2], 0.5, _p); u.uPos.value.copy(_p);
      bez(j.arc[0], j.arc[1], j.arc[2], 0.56, _a); u.uDir.value.copy(_a); u.uRotOn.value = 1;
      /* 0.37 strip lengths per second: never an integer number of px per 30/60 Hz frame */
      u.uScroll.value = -(e * 0.37 % 1);
    } else if (j.place === 'limb') {
      /* bottom centre on the limb, +y radial (up and a little right): the star's screen radius */
      var NS = window.NETSCENE, rpx = 10;
      if (NS && NS.cam) {
        var d = NS.cam.position.distanceTo(j.anc), f = window.innerHeight / (2 * Math.tan(NS.cam.fov * Math.PI / 360));
        rpx = Math.max(6, Math.min(0.12 * window.innerHeight, (j.r || 9) * f / Math.max(1, d)));
      }
      u.uRot.value = -0.45; u.uOff.value.set(0, rpx + 0.5 * j.hPx * 0.92);
    }
  }

  /* ---------------- the director ---------------- */
  function nextBeat(t) {
    var NS = window.NETSCENE, TR = NS && NS.tour, B = NS && NS.T_BEAT || 0.4;
    var a = TR ? TR.t0 : 0;
    return a + Math.ceil((t - a) / B - 1e-6) * B;
  }
  function enqueue(m, via) {
    if (!m || !m.id || !KIND[m.kind]) return;
    if (M.seen[m.id]) return;
    M.seen[m.id] = 1; M.seenN.push(m.id); if (M.seenN.length > 800) delete M.seen[M.seenN.shift()];
    M.st.got++;
    if (M.q.length >= MAX_Q) { M.q.shift(); M.st.dropped++; }
    M.q.push({ m: m, at: (window.NETSCENE && NETSCENE.t) || 0, plan: null, via: via || 'poll' });
  }
  function direct(t) {
    var NS = window.NETSCENE, TR = NS && NS.tour; if (!NS || !TR || !TR.stops || NS.phase !== 'tour') return;
    for (var i = 0; i < M.q.length; i++) {
      var it = M.q[i], m = it.m, tier = m.tier || 1, age = t - it.at;
      if (it.plan === 'cut') { if (age > WAIT_S + 10) { M.q.splice(i--, 1); M.st.dropped++; } continue; }   // waits for its arrival
      var p = anchorOf(m, _w), vis = p && onScreen(p);
      if (tier === 3) { if (vis && freeSlot()) start(m, t, { via: 'here', wait: age }); else M.st.dropped++; M.q.splice(i--, 1); continue; }
      if (vis) {
        if (!it.beat) it.beat = nextBeat(t);
        if (t >= it.beat && freeSlot()) { if (start(m, t, { via: 'here', wait: age })) { M.q.splice(i--, 1); continue; } }
        if (age > WAIT_S) { M.q.splice(i--, 1); M.st.dropped++; }
        continue;
      }
      it.beat = 0;
      if (tier === 1 && t - M.lastCut >= CUT_GAP && !NS.cut && !TR.cutting && TR.phase === 'hold' && TR.cutHold == null && !TR.manual) {
        var si = stopFor(m);
        if (si >= 0 && si !== TR.idx) {
          it.plan = 'cut'; M.lastCut = t; M.st.cut++;
          NS.cut = { idx: si, hold: NS.T_BAR || 1.6, moment: m.id, onArrive: (function (item) { return function (tArr) {
            var k = M.q.indexOf(item); if (k >= 0) M.q.splice(k, 1);
            pendingStarts.push({ m: item.m, at: tArr, via: 'cutaway', wait: tArr - item.at });
          }; })(it) };
          continue;
        }
      }
      if (age > WAIT_S) { M.q.splice(i--, 1); M.st.dropped++; }
    }
  }
  var pendingStarts = [];               // {m, at (scene t), via}: starts at a fixed time (arrivals, replay bars)
  function runPending(t) {
    for (var i = 0; i < pendingStarts.length; i++) {
      var p = pendingStarts[i];
      if (t + 1e-3 < p.at) continue;
      if (start(p.m, t, { via: p.via, wait: p.wait })) { pendingStarts.splice(i--, 1); continue; }
      if (t - p.at > 2.5) { pendingStarts.splice(i--, 1); M.st.dropped++; }   // no slot / asset for a whole bar and a half
    }
  }
  function tick(t) {
    M.now = t;
    if (!ensureGroup()) return;
    runPending(t);
    direct(t);
    for (var i = 0; i < M.slots.length; i++) if (M.slots[i].busy) drawSlot(M.slots[i], t);
    var NS = window.NETSCENE;
    if (NS && NS.moment && t >= (M.momentUntil || 0)) NS.moment = null;
  }

  /* ---------------- the feed ---------------- */
  function awake() { var D = window.NB_DARK; return !D || D.state === 'awake' || D.state === 'waking'; }
  function poll() {
    if (!awake() || M.inflight) return;
    M.inflight = true;
    fetch('/api/moments', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      M.inflight = false;
      if (!j || typeof j !== 'object') return;
      var now = +j.now || Date.now() / 1000;
      (Array.isArray(j.recent) ? j.recent : []).forEach(function (m) {
        if (!m || m.replay) return;
        var emit = +m.emit || +m.t || now;
        if (now - emit > STALE_S) { M.seen[m.id] = M.seen[m.id] || 2; return; }   // older than the poll window: never played late
        enqueue(m, 'poll');
      });
      if (Array.isArray(j.replay) && M.wantReplay) { M.replay = j.replay; M.wantReplay = false; }
    })['catch'](function () { M.inflight = false; });
  }

  /* ---------------- dark / wake / replay ---------------- */
  function clearAll() {
    M.q.length = 0; pendingStarts.length = 0;
    for (var i = 0; i < M.slots.length; i++) { var s = M.slots[i]; s.busy = false; s.job = null; s.mesh.visible = false; }
    if (window.NETSCENE) NETSCENE.moment = null;
  }
  var API = {
    dark: function () { clearAll(); M.replay = null; M.wantReplay = false; },
    wake: function () {
      clearAll(); M.replay = null; M.wantReplay = true; M.inflight = false;
      fetch('/api/moments', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
        if (j && Array.isArray(j.replay)) M.replay = j.replay;
        (j && Array.isArray(j.recent) ? j.recent : []).forEach(function (m) { if (m && m.id) M.seen[m.id] = M.seen[m.id] || 2; });   // the replay covers them
        M.wantReplay = false;
      })['catch'](function () { M.wantReplay = false; });
    },
    /* the wake's core flash: supernova frames 0-3 at half the tier-1 size, eased out by the end of the reveal */
    flash: function (pos, t) {
      if (!ensureGroup()) return false;
      var NS = window.NETSCENE, slot = M.slots[0];
      slot.busy = false;
      var ok = start({ id: 'wake-flash', kind: 'alert', tier: 1 }, t, { slot: slot, anc: pos, flash: true, size: 0.5 * SZ[1], frames: 4, dur: (NS && NS.T_BAR) || 1.6 });
      if (ok) { slot.job.fps = 4 / 0.35; slot.job.k = 1.6; M.st.flash++; }
      return ok;
    },
    /* the first beat of a wake: up to 4 replay moments, one bar each, highest priority first */
    replayStart: function (t) {
      var NS = window.NETSCENE, TR = NS && NS.tour, B = (NS && NS.T_BAR) || 1.6;
      var L = (M.replay || []).filter(function (m) { return m && m.id && KIND[m.kind] && (m.tier || 1) < 3; });
      L.sort(function (a, b) { return ((a.tier || 1) - (b.tier || 1)) || ((b.sev || 0) - (a.sev || 0)) || ((+b.t || 0) - (+a.t || 0)); });
      L = L.slice(0, REPLAY_MAX); M.replay = null;
      if (!L.length || !TR) return 0;
      L.forEach(function (m) { m.replay = true; M.seen[m.id] = 1; });
      var all = L.every(function (m) { var p = anchorOf(m, _w); return p && onScreen(p); });
      var here = TR.stops[TR.idx], ov = overviewIdx();
      if (all || !here || !here.list || ov < 0) {
        L.forEach(function (m, i) { pendingStarts.push({ m: m, at: t + i * B, via: 'replay-here' }); });
        return L.length;
      }
      NS.cut = { idx: ov, hold: L.length * B, replay: true, onArrive: function (tArr) {
        L.forEach(function (m, i) { pendingStarts.push({ m: m, at: tArr + i * B, via: 'replay-overview' }); });
      } };
      if (NS.departNow) NS.departNow();
      return 1 + L.length;
    },
    wakeEnd: function () { },
    stats: function () { var o = JSON.parse(JSON.stringify(M.st)); o.queue = M.q.length; o.pending = pendingStarts.length; o.busy = busyN(); o.tex = Object.keys(M.tex); return o; },
    slots: function () { return M.slots.map(function (s) { return s.busy ? { kind: s.job.kind, fx: s.job.fx, e: +(M.now - s.job.t0).toFixed(2), k: +s.u.uK.value.toFixed(2), frame: s.u.uFrame.value, flash: s.job.flash } : null; }); },
    kinds: Object.keys(KIND)
  };
  window.MOMENTS = API;

  /* zero-touch: wrap the tick chain like cinema.js / galaxy.js do */
  (function wrap() {
    var prev = window.netSceneTick;
    if (typeof prev !== 'function') { setTimeout(wrap, 300); return; }
    var w2 = function (t, dt) {
      try { prev(t, dt); }
      finally { try { tick(t); } catch (e) { if (M.st.errors++ < 3) console.warn('moments_fx tick', e && e.message); } }
    };
    /* keep the self-healing wraps' markers (netscene_exo / _flows re-wrap any outer tick without them,
       which would run their tick twice a frame) */
    w2.__exo = prev.__exo; w2.__flows = prev.__flows; window.netSceneTick = w2;
  })();
  boot(0);
  setInterval(poll, POLL_MS);
})();
