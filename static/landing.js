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

  /* 1. Voksel hikoyasi: sahifa surilishi shakllarni almashtiradi */
  const story = $('#bosh'), caps = $$('.cap'), ticks = $$('.ticks i'), bar = $('#bar'), dayCount = $('#dayCount');
  let vox = null;
  try {
    vox = window.EduVoxels && EduVoxels($('#voxels'), {
      shapes: motion ? ['belgi', 'tarqoq', 'kalendar', 'ustunlar', 'xabar'] : ['belgi'],
      place: (p, asp) => {
        const chaos = Math.max(0, 1 - Math.abs(p - 1));
        if (asp > 1) return { x: 0.46 - chaos * 0.2, y: 0.0, zoom: Math.min(2.55, 1.5 * asp) + chaos * 0.5 };
        return { x: 0, y: 0.42 - chaos * 0.1 - clamp(p - 1, 0, 1) * 0.12, zoom: Math.min(3.0 * asp, 1.75) + chaos * 0.6 };
      },
    });
  } catch (e) { $('#voxels').classList.add('no-gl'); }

  const tilt = $('#tilt'), frame = $('#shot'), steps = $('#steps'), main = $('#asosiy');
  let cur = 0, queued = false;
  function onScroll() {
    queued = false;
    const vh = innerHeight;
    bar.classList.toggle('solid', main.getBoundingClientRect().top < 60);
    if (!motion) return;
    const r = story.getBoundingClientRect(), last = caps.length - 1;
    if (r.bottom > -50) {
      const p = clamp(-r.top / (r.height - vh * 1.15), 0, 1) * last;
      const i = Math.min(Math.floor(p), last - 1), f = p - i, e = clamp((f - 0.22) / 0.56, 0, 1);
      if (vox) vox.go(i + e);
      story.style.setProperty('--scrim', Math.max(0, 1 - Math.abs(p - 1) * 1.3).toFixed(2));
      const on = Math.round(p);
      if (on !== cur) { cur = on; caps.forEach((c, k) => { c.classList.toggle('on', k === cur); c.classList.toggle('gone', k < cur); }); }
      ticks.forEach((t, k) => t.style.setProperty('--p', clamp(p - k + 0.5, 0, 1)));
      const d = clamp((p - 1.45) / 0.45, 0, 1);
      dayCount.firstChild.nodeValue = money(950000 - 475000 * (1 - Math.pow(1 - d, 3))) + ' ';
    }
    const t = tilt.getBoundingClientRect();
    if (t.top < vh && t.bottom > 0) frame.style.setProperty('--k', clamp((vh - t.top) / (vh * 0.72), 0, 1).toFixed(3));
    const s = steps.getBoundingClientRect();
    if (s.top < vh && s.bottom > 0) {
      const k = clamp((vh * 0.86 - s.top) / (vh * 0.5), 0, 1);
      steps.style.setProperty('--k', k.toFixed(3));
      $$('li', steps).forEach((li, n) => li.classList.toggle('in', k > n / 4 + 0.03));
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
    const lg = new IntersectionObserver((es) => {
      if (!es[0].isIntersecting) return;
      lg.disconnect(); $$('#ledger .r').forEach((r, i) => setTimeout(() => r.classList.add('in'), 200 + i * 330));
    }, { threshold: 0.3 });
    lg.observe($('#ledger'));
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
  const st = { fee: 950000, disc: 0, day: 16, paid: false }, days = $('#days'), slip = $('#slip'), pay = $('#pay');
  for (let i = 1; i <= 30; i++) { const c = document.createElement('i'); c.textContent = i; days.append(c); }
  function row(text, amount, fresh) {
    const d = document.createElement('div'), a = document.createElement('span'), b = document.createElement('b');
    a.textContent = text; b.textContent = (amount < 0 ? '−' : amount > 0 ? '+' : '') + money(Math.abs(amount)); b.className = amount < 0 ? 'neg' : 'pos';
    if (fresh) d.className = 'new';
    d.append(a, b); return d;
  }
  function calc(fresh) {
    const n = 31 - st.day, sum = Math.round((st.fee * (1 - st.disc / 100) * n) / 30);
    $$('i', days).forEach((c, i) => { c.classList.toggle('on', i + 1 >= st.day); c.style.setProperty('--d', Math.abs(i + 1 - st.day)); });
    $('#dayLbl').textContent = st.day + '-sentabr';
    $('#why').textContent = `${money(st.fee)} so'm${st.disc ? ` − ${st.disc}%` : ''} × ${n} / 30 kun`;
    roll($('#sum'), sum);
    const rows = [row(`Sentabr oyi, ${n}/30 kun`, -sum, fresh === 'all')];
    if (st.paid) rows.push(row("To'lov, Click", sum, fresh === 'pay'));
    rows.push(row('Balans', st.paid ? 0 : -sum, fresh === 'pay'));
    slip.replaceChildren(...rows);
    pay.textContent = st.paid ? 'Qaytadan boshlash' : "To'lovni qabul qilish";
  }
  $('#day').addEventListener('input', (e) => { st.day = Number(e.target.value); st.paid = false; calc(); });
  $$('#calc .seg').forEach((s) => seg(s, (b) => { st[s.dataset.k] = Number(b.dataset.v); st.paid = false; calc('all'); }));
  pay.addEventListener('click', () => { st.paid = !st.paid; calc(st.paid ? 'pay' : 'all'); });
  calc();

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
