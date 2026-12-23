(function () {
  'use strict';
  const $ = (s, r) => (r || document).querySelector(s), $$ = (s, r) => [...(r || document).querySelectorAll(s)];
  const motion = document.documentElement.classList.contains('motion');
  const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
  const money = (n) => Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ' ');

  // Raqam eski qiymatdan yangisiga aylanib o'tadi
  const rolls = new WeakMap();
  function roll(el, to, ms) {
    const from = Number(el.dataset.now || el.textContent.replace(/\D/g, '')) || 0;
    cancelAnimationFrame(rolls.get(el)); el.dataset.now = to;
    if (!motion) { el.textContent = money(to); return; }
    const t0 = performance.now();
    const step = (t) => {
      const k = clamp((t - t0) / (ms || 550), 0, 1), e = 1 - Math.pow(1 - k, 4);
      el.textContent = money(from + (to - from) * e);
      if (k < 1) rolls.set(el, requestAnimationFrame(step));
    };
    rolls.set(el, requestAnimationFrame(step));
  }

  /* 1. Bosh qism: kublar belgidan boshlab uch ishni navbat bilan ko'rsatadi. Bosilsa, o'sha ishda to'xtaydi */
  const hero = $('#bosh'), bar = $('#bar'), trio = $$('#trio button');
  let vox = null, at = 0, turn = 0, stay = false;
  try {
    vox = window.EduVoxels && EduVoxels($('#voxels'), {
      shapes: motion ? ['belgi', 'kalendar', 'ustunlar', 'xabar', 'kalendar'] : ['belgi'],
      place: (p, asp) => (innerWidth > 800 ? { x: 0.47, y: 0.12, zoom: Math.min(2.3, 1.36 * asp) } : { x: 0, y: 0, zoom: Math.min(2.6 * asp, 3) }),
    });
  } catch (e) { $('#voxels').classList.add('no-gl'); }
  function glide(from, to, done) {
    const t0 = performance.now(), my = ++turn;
    const step = (t) => {
      if (my !== turn) return;
      const k = clamp((t - t0) / 1300, 0, 1);
      if (vox) vox.go(from + (to - from) * (k < 0.5 ? 2 * k * k : 1 - Math.pow(-2 * k + 2, 2) / 2));
      if (k < 1) requestAnimationFrame(step); else if (done) done();
    };
    requestAnimationFrame(step);
  }
  function scene(n) {
    trio.forEach((b, i) => { b.classList.toggle('on', i === n - 1); b.setAttribute('aria-pressed', i === n - 1); });
    hero.classList.toggle('play', !stay);
    // Oxirgisidan birinchisiga o'tishda orqaga aylanmasin: birinchi shakl ro'yxat oxirida ham bor
    if (at === 3 && n === 1) glide(3, 4, () => { if (vox) vox.jump(1); }); else { if (at === 0 && vox) vox.jump(n - 1); glide(at === 0 ? n - 1 : at, n); }
    at = n;
  }
  if (motion) {
    let left = 0;
    trio.forEach((b, i) => {
      b.addEventListener('click', () => { stay = true; if (at !== i + 1) scene(i + 1); else hero.classList.remove('play'); });
      // Vaqtni CSS chizig'i o'lchaydi: ekranda ko'rinmasa yoki sahifa yopiq bo'lsa u ham to'xtaydi
      $('i', b).addEventListener('animationend', () => { if (!stay) scene((at % 3) + 1); });
    });
    left = setTimeout(() => { if (!at) scene(1); }, 4200);
    trio.forEach((b) => b.addEventListener('click', () => clearTimeout(left), { once: true }));
    new IntersectionObserver((e) => hero.classList.toggle('away', !e[0].isIntersecting)).observe(hero);
  }

  const tilt = $('#tilt'), frame = $('#shot'), steps = $('#steps');
  let queued = false;
  function onScroll() {
    queued = false;
    const vh = innerHeight;
    bar.classList.toggle('solid', scrollY > 24);
    if (!motion) return;
    const t = tilt.getBoundingClientRect();
    if (t.top < vh && t.bottom > 0) frame.style.setProperty('--k', clamp((vh - t.top) / (vh * 0.72), 0, 1).toFixed(3));
    const s = steps.getBoundingClientRect();
    if (s.top < vh && s.bottom > 0) {
      const k = clamp((vh * 0.86 - s.top) / (vh * 0.5), 0, 1);
      steps.style.setProperty('--k', k.toFixed(3));
      $$('li', steps).forEach((li, n) => li.classList.toggle('in', k > n / 3 + 0.03));
    }
  }
  const ask = () => { if (!queued) { queued = true; requestAnimationFrame(onScroll); } };
  addEventListener('scroll', ask, { passive: true }); addEventListener('resize', ask); onScroll();

  /* 2. Ko'ringanda jonlanadigan qismlar */
  $$('.stagger').forEach((g) => [...g.children].forEach((c, i) => c.style.setProperty('--n', i)));
  if (motion) {
    const io = new IntersectionObserver((es) => es.forEach((e) => {
      if (!e.isIntersecting) return;
      io.unobserve(e.target); e.target.classList.add('in');
      const n = $('[data-count]', e.target);
      if (n) { n.dataset.now = 0; n.textContent = '0'; setTimeout(() => roll(n, Number(n.dataset.count), 1100), 550); }
    }), { threshold: 0.18, rootMargin: '0px 0px -6% 0px' });
    $$('.rise, .stagger, [data-scene], .word').forEach((el) => io.observe(el));
  }

  /* 3. Segmentli tugma: oq plashka tanlangan joyga suriladi */
  function seg(box, cb) {
    const th = document.createElement('span'); th.className = 'thumb'; box.prepend(th);
    const move = () => { const b = $('button.on', box); th.style.width = b.offsetWidth + 'px'; th.style.transform = `translateX(${b.offsetLeft}px)`; };
    $$('button', box).forEach((b) => {
      b.setAttribute('aria-pressed', b.classList.contains('on'));
      b.addEventListener('click', () => {
        $$('button', box).forEach((x) => { x.classList.toggle('on', x === b); x.setAttribute('aria-pressed', x === b); });
        move(); cb(b);
      });
    });
    new ResizeObserver(move).observe(box);
    if (document.fonts) document.fonts.ready.then(move);
  }

  /* 4. Kalkulyator: finance.prorate bilan bir xil formula */
  const FEE = 950000, days = $('#days');
  for (let i = 1; i <= 30; i++) { const c = document.createElement('i'); c.textContent = i; days.append(c); }
  function calc(day) {
    const n = 31 - day;
    $$('i', days).forEach((c, i) => { c.classList.toggle('on', i + 1 >= day); c.style.setProperty('--d', Math.abs(i + 1 - day)); });
    $('#dayLbl').textContent = day + '-sentabr';
    $('#why').textContent = `Kurs oyiga ${money(FEE)} so'm, 30 kundan ${n} kuni`;
    roll($('#sum'), Math.round((FEE * n) / 30));
  }
  $('#day').addEventListener('input', (e) => calc(Number(e.target.value)));
  calc(16);

  /* 5. Narxlar: oylik / yillik */
  seg($('#period'), (b) => {
    const k = b.dataset.y === '1' ? 'y' : 'm';
    $$('.amt b[data-m]').forEach((el) => roll(el, Number(el.dataset[k])));
    $$('.plan .tot span').forEach((el) => { el.textContent = el.dataset[k]; });
  });

  /* 6. Ekranlar: o'zi almashadi, bosilsa to'xtaydi */
  const tabsBox = $('.tabs'), tabs = $$('button', tabsBox);
  let timer = 0, held = false;
  function show(i, user) {
    if (user) { held = true; tabsBox.classList.remove('play'); clearTimeout(timer); }
    const b = tabs[i];
    tabs.forEach((t) => { t.setAttribute('aria-selected', t === b); t.tabIndex = t === b ? 0 : -1; });
    const im = new Image(); im.alt = b.dataset.alt; im.className = 'new'; im.src = b.dataset.src;
    im.decode().catch(() => {}).then(() => { if (b.getAttribute('aria-selected') !== 'true') return; frame.append(im); setTimeout(() => { while (frame.children.length > 1) frame.firstElementChild.remove(); }, 950); });
    if (!held && motion) next(i);
  }
  function next(i) { clearTimeout(timer); timer = setTimeout(() => show((i + 1) % tabs.length), 6000); }
  tabs.forEach((t, i) => {
    t.addEventListener('click', () => show(i, true));
    t.addEventListener('keydown', (e) => {
      const d = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
      if (d) { const j = (i + d + tabs.length) % tabs.length; show(j, true); tabs[j].focus(); }
    });
  });
  if (motion) new IntersectionObserver((e) => {
    if (held) return;
    const i = tabs.findIndex((t) => t.getAttribute('aria-selected') === 'true');
    tabsBox.classList.toggle('play', e[0].isIntersecting);
    if (e[0].isIntersecting) next(i); else clearTimeout(timer);
  }, { threshold: 0.35 }).observe(frame);

  if ($('.flash')) $('#ariza').scrollIntoView({ behavior: 'auto' });
})();
