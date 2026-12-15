/* motion.js - THE one place where data becomes motion on the wall.
   ---------------------------------------------------------------------------
   docs/contracts.md section 3 (motion grammar). Every animated thing on the wall
   that is driven by a measurement takes its curve from here, so "how fast
   does a busy device move" has exactly one answer, and nothing can exceed the
   caps below whatever the traffic does.

   RULES
   * dt-based and clamped: callers integrate with dt <= MOTION.DT_MAX (50 ms).
     Smoothing uses MOTION.ease(dt, rate) = 1 - exp(-dt*rate), never a fixed
     per-frame fraction.
   * Every mapping is log-scaled (traffic spans 6 decades) and CAPPED.
   * Absent measurement -> the "unmeasured" value, never the idle-0 value
     pretending to be a measurement (honesty rule from contracts section 1).

   TABLE (inputs are bits/s unless noted)
     actU(bps)        u = clamp((log10(bps) - 3) / 5, 0, 1)
                      1 kb/s -> 0, 100 Mb/s -> 1
     orbitOmega(u)    epicycle angular speed, rad/s
                      0.070 (90 s/rev, idle) .. 0.524 (12 s/rev) ; unmeasured 0.045
                      down -> 0 (the body stops IN PLACE)
     orbitRadius      fixed 0.22 x layout SPACING (wall: ~4 world units), so a
                      body never leaves its slot: max linear speed ~2 units/s
     spinOmega(cls,u) sprite self-spin, rad/s = manifest.spin x (0.5 + u), cap 0.6
     pulsePeriod(rtt) brightness breathing period, s = clamp(2 + 2*log10(1+rtt_ms), 2, 8)
                      0.4 ms -> 2.3 s, 10 ms -> 4.1 s, 100 ms -> 6.0 s; no rtt -> no pulse
     pulseDepth       +-12 % brightness (never a strobe; video safe)
     brightness(u)    0.66 + 0.34u ; unmeasured 0.7 ; idle 0.55 ; unknown 0.5 ; down 0.30 + desaturated
     flowLaps(u,len)  particle laps/s along a link = min((50 + 240u)/len, FLOW_LAPS_MAX)
     FLOW_LAPS_MAX    0.6 laps/s (a short chord can never whip particles round)
     flowCount(u,max) particles per direction = max(1, round(u*max)) (0 when idle)
     birth            new:true (first 10 min) -> a ring flare every 3.2 s at the
                      body's slot, envelope fades linearly over the 10 minutes,
                      keyed to first_seen so every screen shows the same age
   --------------------------------------------------------------------------- */
(function (root) {
  'use strict';
  var TAU = Math.PI * 2;
  var M = {
    DT_MAX: 0.05,
    OMEGA_MIN: TAU / 90, OMEGA_MAX: TAU / 12, OMEGA_UNMEASURED: TAU / 140,
    ORBIT_R_FRAC: 0.22,
    SPIN_MAX: 0.6,
    PULSE_MIN: 2, PULSE_MAX: 8, PULSE_DEPTH: 0.12,
    FLOW_LAPS_MAX: 0.6,
    BIRTH_S: 600, BIRTH_EVERY: 3.2,
    clampDt: function (dt) { dt = +dt; return dt > 0 ? (dt > M.DT_MAX ? M.DT_MAX : dt) : 0; },
    ease: function (dt, rate) { return 1 - Math.exp(-dt * rate); },
    actU: function (bps) {
      bps = +bps;
      if (!(bps > 1e3)) return bps >= 0 ? 0 : -1;          // -1 = not measured
      var u = (Math.log(bps) / Math.LN10 - 3) / 5;
      return u > 1 ? 1 : u;
    },
    orbitOmega: function (u, status) {
      if (status === 'down') return 0;
      if (u < 0) return M.OMEGA_UNMEASURED;
      return M.OMEGA_MIN + (M.OMEGA_MAX - M.OMEGA_MIN) * u;
    },
    spinOmega: function (base, u) {
      var s = (+base || 0.1) * (0.5 + Math.max(0, u));
      return s > M.SPIN_MAX ? M.SPIN_MAX : s;
    },
    pulsePeriod: function (rtt) {
      if (rtt == null || !(rtt >= 0)) return 0;              // 0 = no pulse
      var p = 2 + 2 * Math.log(1 + rtt) / Math.LN10;
      return p < M.PULSE_MIN ? M.PULSE_MIN : p > M.PULSE_MAX ? M.PULSE_MAX : p;
    },
    brightness: function (u, status) {
      if (status === 'down') return 0.30;
      if (status === 'unknown') return 0.5;
      if (status === 'idle') return 0.55;
      return u < 0 ? 0.7 : 0.66 + 0.34 * u;
    },
    flowLaps: function (u, len) {
      var r = (50 + 240 * u) / Math.max(1, len);
      return r > M.FLOW_LAPS_MAX ? M.FLOW_LAPS_MAX : r;
    }
  };
  root.NB_MOTION = M;

  /* ---------------------------------------------------------------------------
     DIRECTION LAYER - browser only; the tables above stay pure.
     * M.reel     ?reel=1 on either page: the showcase lap for showing off / video capture. The same tour engine and
                  the same lightstate contract; only the timing (2-bar legs, 4/5-bar holds), the stop list (best stops)
                  and the chrome (no cursor, no debug, title-safe margins) change. ?reel=1&aspect=9x16 in a portrait
                  window (1080x1920) stacks the calm panels for vertical video (M.reel.tall, html.nb-reel-916).
     * M.reduced  prefers-reduced-motion: no slides, no count-ups, no hold drift; fades and the tour itself remain.
     * M.lite     set by nexus.js (TV web engines, phones): the same as reduced for everything in this layer.
     * M.ui       count(root, sel) numbers count up to their printed value (ease-out, ~0.5 s, one write per 2 frames,
                  the owner's next write always wins); enter(nodes) a staggered 6 px rise + fade (compositor only).
     One easing family everywhere: cubic-bezier(.22,.61,.36,1) (ease-out), 200-400 ms. Nothing loops, bounces or flashes.
     --------------------------------------------------------------------------- */
  var doc = root.document, loc = root.location;
  if (!doc || !loc || !doc.documentElement) return;
  var H = doc.documentElement, q = loc.search || '';
  function flag(n) { var m = new RegExp('[?&]' + n + '=([^&#]*)').exec(q); return m ? decodeURIComponent(m[1]).toLowerCase() : null; }
  var rf = flag('reel'), asp = flag('aspect') || '';
  var mq = null; try { mq = root.matchMedia ? root.matchMedia('(prefers-reduced-motion: reduce)') : null; } catch (e) {}
  M.reduced = !!(mq && mq.matches);
  M.lite = false;
  M.reel = (rf && rf !== '0') ? { legBars: 2, holdBars: 4, wideBars: 5, want916: asp === '9x16' || asp === '9:16', tall: false } : null;
  M.EASE = 'cubic-bezier(.22,.61,.36,1)';
  function calm() { return M.reduced || M.lite; }
  function cls() {
    if (M.reel) M.reel.tall = M.reel.want916 && root.innerHeight > root.innerWidth;
    H.classList.toggle('nb-reel', !!M.reel);
    H.classList.toggle('nb-reel-916', !!(M.reel && M.reel.tall));
    H.classList.toggle('nb-calm', calm());
  }
  M.setLite = function (v) { M.lite = !!v; cls(); };
  cls();
  if (M.reel && M.reel.want916 && root.addEventListener) root.addEventListener('resize', cls);
  if (mq) { var onMq = function () { M.reduced = !!mq.matches; cls(); }; if (mq.addEventListener) mq.addEventListener('change', onMq); else if (mq.addListener) mq.addListener(onMq); }

  /* count-ups: a few short-lived records, one rAF while any is live. A leaf's text may hold several numbers
     ("17 devices · 7 switches"); names, clocks, dates, addresses and versions are left alone. */
  var CU = [], cuRaf = 0, cuN = 0, NUMG = /\d[\d,]*(?:\.\d+)?/g;
  function fmt(v, dec, comma) { var t = v.toFixed(dec); return comma ? t.replace(/\B(?=(\d{3})+(?!\d))/g, ',') : t; }
  function cuText(c, e) {
    var t = c.parts[0];
    for (var i = 0; i < c.nums.length; i++) { var n = c.nums[i]; t += fmt(n.from + (n.to - n.from) * e, n.dec, n.comma) + c.parts[i + 1]; }
    return t;
  }
  function cuTick(now) {
    cuRaf = 0; var live = 0; cuN++;
    for (var i = 0; i < CU.length; i++) {
      var c = CU[i]; if (!c) continue;
      if (!c.el.isConnected || c.el.textContent !== c.last) { CU[i] = null; continue; }     // rewritten or replaced: the owner wins
      var u = (now - c.t0) / c.ms;
      if (u >= 1) { c.el.textContent = c.fin; CU[i] = null; continue; }
      live++;
      if ((cuN & 1) || u <= 0) continue;                                                 // 30 writes/s is plenty
      c.last = cuText(c, 1 - Math.pow(1 - u, 3)); c.el.textContent = c.last;
    }
    if (live) cuRaf = root.requestAnimationFrame(cuTick); else CU.length = 0;
  }
  function count1(el, ms, delay) {
    if (!el || el.children.length || CU.length > 24) return;
    var t = el.textContent; if (!t || t.length > 96) return;
    var parts = [], nums = [], last = 0, m; NUMG.lastIndex = 0;
    while ((m = NUMG.exec(t)) && nums.length < 6) {
      var a = m.index, b = a + m[0].length, pre = t.slice(0, a), rest = t.slice(b, b + 3);
      /* a quantity opens the text or follows a separator; a number after a word is a name ("RTX 3080", "port 1812",
         "14 Dec"), and one inside a clock, date, address or version is not a quantity either: those never count */
      if (!/(?:^|[·\/(,+~<>≤≥↓↑])\s*$/.test(pre) || !/^(?:$| ?[a-zA-Z%°↓↑]| \/ | ?·| ?$)/.test(rest)) continue;
      var dot = m[0].indexOf('.'), ip = (dot < 0 ? m[0] : m[0].slice(0, dot)).replace(/,/g, ''), to = parseFloat(m[0].replace(/,/g, ''));
      if (!(to > 0) || ip.length > 9 || (ip.length >= 4 && dot < 0 && m[0].indexOf(',') < 0)) continue;   // 3080, 2026, 1812: a model, a year, a port
      /* start with the same number of digits, so the text never changes width while it counts */
      var from = ip.length > 1 ? Math.pow(10, ip.length - 1) : 0; if (from >= to) continue;
      parts.push(t.slice(last, a)); last = b;
      nums.push({ from: from, to: to, dec: dot < 0 ? 0 : m[0].length - dot - 1, comma: m[0].indexOf(',') >= 0 });
    }
    if (!nums.length) return;
    parts.push(t.slice(last));
    var c = { el: el, parts: parts, nums: nums, fin: t, ms: ms, t0: root.performance.now() + (delay || 0), last: '' };
    c.last = cuText(c, 0); el.textContent = c.last; CU.push(c);
  }
  var EN = 0;
  M.ui = {
    calm: calm,
    /* count(root, selector, ms, stagger): every matching leaf whose text starts with a number */
    count: function (rootEl, sel, ms, stagger) {
      if (calm() || !rootEl || !root.requestAnimationFrame) return;
      var L = sel ? rootEl.querySelectorAll(sel) : [rootEl];
      for (var i = 0; i < L.length && i < 12; i++) count1(L[i], ms || 520, (stagger || 0) * i);
      if (CU.length && !cuRaf) cuRaf = root.requestAnimationFrame(cuTick);
    },
    /* enter(nodes, step): replay the staggered rise on these nodes (two identical keyframe names alternate, so the
       replay needs no forced layout) */
    enter: function (nodes, step) {
      if (calm() || !nodes) return;
      EN ^= 1;
      for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i]; if (!n || !n.style) continue;
        n.style.setProperty('--mo-d', ((step == null ? 60 : step) * i) + 'ms');
        n.classList.remove(EN ? 'mo-in-b' : 'mo-in-a'); n.classList.add(EN ? 'mo-in-a' : 'mo-in-b');
      }
    }
  };
  /* The stylesheet. Rules are keyed on ids, so one sheet serves both pages. Slides use the individual `translate` /
     `scale` properties: they compose with the pages' own transforms, stay on the compositor, and an engine without
     them simply keeps the fades. html.nb-calm (reduced motion, LITE) turns every slide off. */
  var E = 'var(--mo-e)', NC = 'html:not(.nb-calm) ', W = NC + 'body.hero', R = 'html.nb-reel ', V = 'html.nb-reel-916 ', VW = V + 'body.hero ';
  var WP = ['.vz', '#nbops', '#st-emby', '#st-ai'], WT = ['.nbp:not(#nbops)', '#h-aud'], TP = ['#status', '#card-l', '#card-r'];
  function wp(L, pre, post) { for (var i = 0, o = []; i < L.length; i++) o.push(pre + ' ' + L[i] + post); return o.join(','); }
  var css = [
    ':root{--mo-e:' + M.EASE + '}',
    '@keyframes mo-in-a{from{opacity:0;translate:0 6px}}@keyframes mo-in-b{from{opacity:0;translate:0 6px}}',
    '.mo-in-a{animation:mo-in-a .34s ' + E + ' var(--mo-d,0ms) backwards}.mo-in-b{animation:mo-in-b .34s ' + E + ' var(--mo-d,0ms) backwards}',
    'html.nb-calm .mo-in-a,html.nb-calm .mo-in-b{animation:none}',
    '@media (prefers-reduced-motion:reduce){.mo-in-a,.mo-in-b{animation:none}}',
    R + ',' + R + '*{cursor:none!important}',
    /* WALL. The story line: the old line fades in place (0.18 s), the new one rises 5 px into it (0.3 s). */
    W + ' #story span{translate:0 5px;transition:opacity .18s ' + E + ',translate 0s .18s}',
    W + ' #story span.on{translate:0 0;transition:opacity .3s ' + E + ' .16s,translate .3s ' + E + ' .16s}',
    /* the stop caption: out in place, then the name and (70 ms later) the facts row rise 6 px */
    NC + '#cin .cname,' + NC + '#cin .cfacts{transition:opacity .3s ' + E + ',translate .34s ' + E + '}',
    NC + '#cin .cfacts{transition-delay:70ms}',
    NC + '#cin.swap .cname,' + NC + '#cin.swap .cfacts{translate:0 6px;transition:opacity .2s ' + E + ',translate 0s .2s}',
    /* the side panels: 6 px outward and 25 % for the leg (hero.js owns the opacity), back in 0.4 s, top to bottom,
       60 ms apart; where hero.js eases `top` (0.45 s) it still does, where it does not (#nbops, .vz) it still does not */
    wp(WP, W, ':not(.fs-out)') + '{transition:opacity .4s ' + E + ' var(--mo-p,0ms),translate .4s ' + E + ' var(--mo-p,0ms)}',
    wp(WT, W, ':not(.fs-out)') + '{transition:opacity .4s ' + E + ',translate .4s ' + E + ',top .45s ease}',
    wp(WP, W + '.nb-travel', ':not(.fs-out)') + '{transition:opacity .3s ' + E + ',translate .3s ' + E + '}',
    wp(WT, W + '.nb-travel', ':not(.fs-out)') + '{transition:opacity .3s ' + E + ',translate .3s ' + E + ',top .45s ease}',
    W + '.nb-travel #vzcomp,' + W + '.nb-travel #nbops,' + W + '.nb-travel #st-emby{translate:-6px 0}',
    W + '.nb-travel #vzaud,' + W + '.nb-travel #vzprob{translate:6px 0}',
    '#nbops{--mo-p:60ms}#st-emby{--mo-p:120ms}#vzaud{--mo-p:30ms}#vzprob{--mo-p:90ms}',
    /* TV. The three panels: the same 6 px and the same stagger around a leg (nexus.html owns the 35 % dim). */
    wp(TP, NC + 'body:not(.nx-ready):not(.nx-boot)', '') + '{transition:opacity .5s ' + E + ' var(--mo-p,0ms),translate .4s ' + E + ' var(--mo-p,0ms),transform .5s ' + E + '}',
    wp(TP, NC + 'body.nx-leg:not(.nx-ready)', '') + '{transition-delay:0s}',
    NC + 'body.nx-leg #card-l{translate:-6px 0}' + NC + 'body.nx-leg #card-r,' + NC + 'body.nx-leg #status{translate:6px 0}',
    '#card-l{--mo-p:70ms}#card-r{--mo-p:140ms}',
    /* REEL, TV 16:9: the HUD moves in to the title-safe frame (5 %); the data-age stamp goes */
    R + '#clock{left:5vw;top:5vh}' + R + '#date{left:5vw;top:calc(5vh + 24px)}' + R + '#alert{top:calc(5vh - 3px)}',
    R + '#status{right:5vw;top:5vh}' + R + '#card-l{left:5vw}' + R + '#card-r{right:5vw}',
    R + '#caption{bottom:5vh}' + R + '#legend.hud{left:5vw;bottom:5vh}' + R + '#updated{display:none}',
    /* REEL 9:16 (portrait window, 1080x1920 for Shorts / Reels), TV: the scene owns the frame. ONE
       small panel (Estate, top right, its status dots are the only colour), the clock top left, ONE caption block low
       in the frame but clear of the platform's own title / button band (bottom ~15 %, right ~12 %). Sized for a phone:
       a 1080 px frame is ~390 pt wide there, so body text is >= 22 px, the stop name 44 px. The two node cards, the
       alert chip, the date, the legend and the data-age stamp go; nothing overlaps. Only html.nb-reel-916 (set by
       motion.js for ?reel=1&aspect=9x16 in a portrait window) carries these: every other layout is untouched. */
    V + '#card-l,' + V + '#card-r,' + V + '#alert,' + V + '#date,' + V + '#legend.hud,' + V + '#updated{display:none!important}',
    V + '#clock{top:6vh;left:7vw;font-size:30px;font-weight:600}',
    V + '#status{top:6vh;right:7vw;left:auto;transform:none;scale:1.5;transform-origin:100% 0}',
    V + '#caption{left:6vw;right:12vw;bottom:17vh}',
    /* a soft dark pool behind the caption block (no box, no edge): the facts stay readable over a bright galaxy core */
    V + '#caption::before{content:"";position:absolute;left:-8vw;right:-14vw;top:-36px;bottom:-44px;z-index:-1;pointer-events:none;' +
      'background:radial-gradient(closest-side,rgba(3,5,9,.5),rgba(3,5,9,.28) 55%,rgba(3,5,9,0))}',
    V + '#story{max-width:none;height:auto;min-height:84px;line-height:42px;font-size:32px;white-space:normal;margin-bottom:14px;' +
      'display:flex;align-items:flex-end;justify-content:center;text-wrap:balance}',
    V + '#cap{font-size:46px;gap:14px}' + V + '#sync{width:16px;height:16px;border-width:2.5px}',
    V + '#capsub{font-size:24px;margin-top:10px;white-space:normal}' + V + '#capsub .facts{flex-wrap:wrap;justify-content:center;gap:8px 28px}',
    V + '#capsub .f{gap:8px}' + V + '#capsub .f em,' + V + '#capsub .f small{font-size:22px}' + V + '#capsub .f b{font-size:30px}',
    /* scene labels: readable on a phone, still one quiet line */
    V + '.lbl{font-size:22px}' + V + '.lbl.gal b,' + V + '.lbl.planet b{font-size:26px}' + V + '.lbl.lab b::after{font-size:13px;line-height:15px}',
    /* REEL 9:16, wall: both panel columns start under the top bar (hero.js stacks the followers from the leaders'
       rects, so a scaled leader carries its column), the caption block is raised and enlarged */
    V + '{--sx:5vw}',
    VW + '#herotop{top:7vh}' + VW + '#vzcomp,' + VW + '#vzaud{top:12vh!important}',
    wp(WP.concat(WT), V + 'body.hero', '') + '{scale:1.3;transform-origin:0 0}' + VW + '#vzaud,' + VW + '#vzprob,' + VW + '#h-aud{transform-origin:100% 0}',
    VW + '#cin{bottom:13vh!important;left:14vw;right:14vw;scale:1.3;transform-origin:50% 100%}',
    VW + '#story{bottom:calc(13vh + 128px)}'
  ].join('\n');
  try { var st = doc.createElement('style'); st.id = 'nb-motion-css'; st.textContent = css; (doc.head || H).appendChild(st); } catch (e) {}
})(typeof window !== 'undefined' ? window : this);
