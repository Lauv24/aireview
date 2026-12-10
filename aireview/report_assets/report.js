// aireview HTML report motion: "the examination". The page is complete without this script.
// Everything moves with transform and opacity (plus two tiny SVG strokes), so it stays on the compositor.
(function () {
  var doc = document.documentElement;
  if (matchMedia('(prefers-reduced-motion: reduce)').matches || !Element.prototype.animate ||
      !('IntersectionObserver' in window)) { doc.classList.remove('js'); return; }

  var E = 'cubic-bezier(.2,.8,.2,1)', SPRING = 'cubic-bezier(.34,1.56,.64,1)';
  function $(s, r) { return (r || document).querySelector(s); }
  function $$(s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); }
  function anim(el, kf, o) { return el.animate(kf, Object.assign({ fill: 'both', easing: E }, o)); }
  function show(el, delay, dist) {
    return anim(el, [{ opacity: 0, transform: 'translateY(' + (dist || 18) + 'px)' },
                     { opacity: 1, transform: 'none' }], { duration: 700, delay: delay || 0 });
  }
  function tick(el, delay, ms) {
    var to = +el.getAttribute('data-n'); if (!(to > 0)) return;
    el.textContent = '0';
    setTimeout(function () {
      var t0 = performance.now();
      (function step(t) {
        var k = Math.min(1, (t - t0) / ms), v = Math.round(to * (1 - Math.pow(1 - k, 3)));
        el.textContent = v; if (k < 1) requestAnimationFrame(step);
      })(t0);
    }, delay);
  }

  // 1. the opening scan: a sheet of light passes down the page
  var sweep = $('.sweep');
  anim(sweep, [{ opacity: 0, transform: 'translateY(-170px)' }, { opacity: 1, offset: .15 },
               { opacity: 1, offset: .8 }, { opacity: 0, transform: 'translateY(' + innerHeight + 'px)' }],
       { duration: 1500, easing: 'cubic-bezier(.45,0,.25,1)' });

  // 2. the header settles in behind the scan
  var head = $('header');
  show($('.status', head), 250, 10);
  $$('h1 .wd', head).forEach(function (w, i) {
    anim(w, [{ opacity: 0, transform: 'translateY(.55em) rotate(4deg)' }, { opacity: 1, transform: 'none' }],
         { duration: 800, delay: 380 + i * 70, easing: SPRING });
  });
  show($('.sub', head), 700, 10);
  $$('.ring', head).forEach(function (r, i) {
    var d = 900 + i * 140, c = $('.fg', r), off = +c.getAttribute('data-off');
    show(r, d, 14);
    c.style.strokeDashoffset = 113.1;
    anim(c, [{ strokeDashoffset: 113.1 }, { strokeDashoffset: off }], { duration: 1300, delay: d + 150 });
    tick($('b', r), d + 150, 1300);
    if (off < 113) anim($('.ping', r), [{ opacity: .7, transform: 'scale(1)' }, { opacity: 0, transform: 'scale(1.7)' }],
                        { duration: 900, delay: d + 1350, fill: 'none' });
  });

  // 3. the examination: the trace draws, a pulse rides it, each stage lights as it passes
  function examine(ex) {
    show(ex, 0, 24);
    var svg = $('.livewrap svg', ex), live = $('.live', svg), alarm = $('.alarm', svg), rider = $('.rider', ex);
    var steps = $$('.step', ex), xs = [100, 300, 500, 700, 900], T = 2600, START = 350;
    var W = svg.getBoundingClientRect().width / 1000, H = svg.getBoundingClientRect().height / 70;
    var len = live.getTotalLength(), N = 90, kf = [], at = [];
    for (var i = 0; i <= N; i++) {
      var p = live.getPointAtLength(len * i / N);
      kf.push({ transform: 'translate(' + (p.x * W).toFixed(1) + 'px,' + (p.y * H).toFixed(1) + 'px)', offset: i / N });
      xs.forEach(function (x, k) { if (at[k] === undefined && p.x >= x) at[k] = i / N; });
    }
    kf[0].opacity = 0; kf[2].opacity = 1; kf[N - 2].opacity = 1; kf[N].opacity = 0;
    for (var j = 1; j < N; j++) if (kf[j].opacity === undefined) kf[j].opacity = 1;
    anim(rider, kf, { duration: T, delay: START, easing: 'linear' });
    // the line is uncovered exactly behind the pulse
    var wrap = $('.livewrap', ex);
    anim(wrap, kf.map(function (k, i) {
      var x = live.getPointAtLength(len * i / N).x;
      return { offset: k.offset, clipPath: 'inset(0 ' + (100 - x / 10).toFixed(2) + '% 0 0)' };
    }), { duration: T, delay: START, easing: 'linear' });
    steps.forEach(function (s, k) {
      var when = START + T * (at[k] || 0);
      setTimeout(function () { s.classList.add('on'); }, when);
      var n = $('strong[data-n]', s); if (n) tick(n, when, 500);
    });
    if (alarm) anim(rider, [{ background: getComputedStyle(alarm).stroke }],
                    { duration: 1, delay: START + T * (at[3] || .7), fill: 'forwards' });
    $$('.spec', ex).forEach(function (s, k) {
      var d = START + T + 150 + k * 110;
      anim($('.bar i', s), [{ transform: 'scaleX(0)' }, { transform: 'scaleX(1)' }], { duration: 750, delay: d });
      anim($('.bar u', s), [{ opacity: 1, transform: 'translateX(-100%)' }, { opacity: 1, transform: 'translateX(380%)' }],
           { duration: 900, delay: d + 500, easing: 'ease-in-out', fill: 'none' });
      anim($('.res', s), [{ opacity: 0, transform: 'translateX(-8px)' }, { opacity: 1, transform: 'none' }],
           { duration: 500, delay: d + 550 });
    });
  }

  // 4. a file: the lens travels the code, magnifies each flagged line, then its diagnosis arrives
  function popCard(card, delay) {
    anim(card, [{ opacity: 0, transform: 'translateX(36px) rotate(1.2deg) scale(.97)' },
                { opacity: 1, transform: 'none' }], { duration: 750, delay: delay, easing: SPRING });
    $$('.in', card).forEach(function (el, i) {
      anim(el, [{ opacity: 0, transform: 'translateY(8px)' }, { opacity: 1, transform: 'none' }],
           { duration: 500, delay: delay + 180 + i * 90 });
    });
  }
  function inspectFile(file) {
    show($('.fhead', file), 0, 12);
    var slide = $('.slide', file), cards = $$('.dxc', file);
    if (!slide) { cards.forEach(function (c, i) { popCard(c, 200 + i * 160); }); return; }
    show(slide, 120, 26);
    var code = $('.code', slide), flagged = $$('.ln.flag', slide);
    var lens = document.createElement('div'), zoom = document.createElement('div');
    lens.className = 'lens'; zoom.className = 'zoom';
    var copy = code.cloneNode(true);
    $$('.ln.flag', copy).forEach(function (l) { l.classList.add('seen'); });
    copy.style.width = code.offsetWidth + 'px';
    zoom.appendChild(copy); lens.appendChild(zoom); slide.appendChild(lens);
    var R = lens.offsetWidth / 2, Z = 1.75, ox = code.offsetLeft, oy = code.offsetTop;
    var stops = flagged.map(function (l) {
      var w = $('.w', l), x = w.offsetLeft + Math.min(w.offsetWidth * .35, 90) + 20;
      return { x: x, y: l.offsetTop + oy + l.offsetHeight / 2, line: l };
    });
    var start = { x: -R, y: (stops[0] ? stops[0].y : 40) - 60 }, end = { x: slide.offsetWidth + R, y: stops.length ? stops[stops.length - 1].y + 40 : 60 };
    var MOVE = 650, DWELL = 900, path = [start].concat(stops).concat([end]);
    var total = 500 + (path.length - 1) * MOVE + stops.length * DWELL, t = 0;
    var lk = [], zk = [], when = [];
    function key(p, op, sc) {
      var o = t / total;
      lk.push({ offset: o, opacity: op, transform: 'translate(' + (p.x - R) + 'px,' + (p.y - R) + 'px) scale(' + sc + ')' });
      zk.push({ offset: o, transform: 'translate(' + (R - Z * (p.x - ox)) + 'px,' + (R - Z * (p.y - oy)) + 'px) scale(' + Z + ')' });
    }
    key(start, 0, .6); t += 500;
    path.slice(1).forEach(function (p, i) {
      var last = i === path.length - 2;
      t += MOVE; key(p, last ? 0 : 1, last ? .6 : 1);
      if (!last) { when.push(t); t += DWELL; key(p, 1, 1); }
    });
    var opts = { duration: total, delay: 450, easing: 'cubic-bezier(.65,0,.35,1)', fill: 'both' };
    lens.animate(lk, opts); zoom.animate(zk, opts);
    setTimeout(function () { lens.remove(); }, 450 + total + 50);
    var shown = {};
    stops.forEach(function (s, i) {
      var at = 450 + when[i];
      setTimeout(function () { s.line.classList.add('seen'); }, at - 120);
      $$('.mk', s.line).forEach(function (m, k) {
        anim(m, [{ transform: 'scale(0)' }, { transform: 'scale(1)' }], { duration: 550, delay: at + k * 90, easing: SPRING });
        var card = $('.dxc[data-no="' + m.getAttribute('data-no') + '"]', file);
        if (card && !shown[m.getAttribute('data-no')]) { shown[m.getAttribute('data-no')] = 1; popCard(card, at + 120 + k * 140); }
      });
    });
    var later = 450 + total - 200;
    cards.forEach(function (c, i) { if (!shown[c.getAttribute('data-no')]) popCard(c, later + i * 140); });
  }

  // 5. everything else just settles in; the verdict gets a slow light across it
  function settle(el) {
    show(el, 0, 20);
    var g = $('.glow', el);
    if (g) anim(g, [{ transform: 'translateX(-120%) skewX(-18deg)' }, { transform: 'translateX(320%) skewX(-18deg)' }],
                { duration: 1600, delay: 450, easing: 'ease-in-out' });
  }

  var io = new IntersectionObserver(function (es) {
    es.forEach(function (e) {
      if (!e.isIntersecting) return;
      io.unobserve(e.target);
      var el = e.target;
      if (el.classList.contains('exam')) examine(el);
      else if (el.classList.contains('file')) inspectFile(el);
      else settle(el);
    });
  }, { threshold: .18, rootMargin: '0px 0px -8% 0px' });
  $$('.exam, .file, .clear, .warn, .verdict, .foot').forEach(function (el) {
    if (el.classList.contains('foot')) el.classList.add('reveal');
    io.observe(el);
  });

  // 6. pointing at a line lights its diagnosis, and the other way round
  function link(on) {
    return function (ev) {
      var t = ev.target.closest('[data-nos], .dxc[data-no]'); if (!t) return;
      var file = t.closest('.file'), nos = (t.getAttribute('data-nos') || t.getAttribute('data-no')).split(' ');
      nos.forEach(function (no) {
        $$('.dxc[data-no="' + no + '"]', file).forEach(function (c) { c.classList.toggle('hot', on); });
        $$('.ln[data-nos~="' + no + '"]', file).forEach(function (l) { l.classList.toggle('hot', on); });
      });
    };
  }
  document.addEventListener('mouseover', link(true));
  document.addEventListener('mouseout', link(false));
})();
