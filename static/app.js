(function () {
  'use strict';
  const $ = (id) => document.getElementById(id), root = document.documentElement;
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const icon = (name) => {
    const NS = 'http://www.w3.org/2000/svg', s = document.createElementNS(NS, 'svg'), u = document.createElementNS(NS, 'use');
    s.setAttribute('class', 'ico'); s.setAttribute('aria-hidden', 'true'); u.setAttribute('href', window.APP.icons + '#' + name); s.append(u); return s;
  };

  /* Tungi rejim: yangi rang tugmadan doira bo'lib yoyiladi */
  const themeBtn = $('themeBtn');
  if (themeBtn) themeBtn.addEventListener('click', () => {
    const next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    const set = () => { root.setAttribute('data-theme', next); localStorage.setItem('algoritm_theme', next); };
    if (still || !document.startViewTransition) return set();
    const r = themeBtn.getBoundingClientRect();
    root.style.setProperty('--tx', r.left + r.width / 2 + 'px'); root.style.setProperty('--ty', r.top + r.height / 2 + 'px');
    // Butun sahifa bitta surat bo'lib ochilishi uchun qismlarning alohida nomlari vaqtincha olinadi
    const parts = [...document.querySelectorAll('.side, .topbar, .dock, .menu a.on, .dock a.on')];
    parts.forEach((p) => { p.style.viewTransitionName = 'none'; });
    root.classList.add('themed');
    document.startViewTransition(set).finished.finally(() => { root.classList.remove('themed'); parts.forEach((p) => { p.style.viewTransitionName = ''; }); });
  });

  /* Xabarlar */
  const ts = $('toastStack');
  if (ts) setTimeout(() => {
    ts.querySelectorAll('.toast').forEach((t) => { t.style.opacity = '0'; t.style.transform = 'translateX(40px)'; });
    setTimeout(() => ts.remove(), 400);
  }, 4500);

  /* Sekin internetda ham bosilgani ko'rinsin: tepada chiziq, tugmada aylana */
  const bar = $('load-bar');
  document.addEventListener('click', (e) => {
    const a = e.target.closest('a[href]');
    if (!a || e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || a.target || a.origin !== location.origin || a.getAttribute('href').startsWith('#')) return;
    bar.classList.add('go'); setTimeout(() => bar.classList.remove('go'), 8000);
  });
  document.addEventListener('submit', (e) => {
    const b = e.submitter;
    if (e.defaultPrevented || !b || !b.classList.contains('btn')) return;
    setTimeout(() => b.classList.add('busy')); setTimeout(() => b.classList.remove('busy'), 5000);
  });
  addEventListener('pageshow', () => { bar.classList.remove('go'); document.querySelectorAll('.busy').forEach((b) => b.classList.remove('busy')); });

  /* Raqamlar noldan sanaladi: faqat data-count qo'yilgan joyda */
  const money = (n) => Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
  if (!still) document.querySelectorAll('[data-count]').forEach((el) => {
    const to = Number(el.dataset.count), text = el.textContent, t0 = performance.now();
    if (!(to > 0)) return;
    const step = (t) => {
      const k = Math.min(Math.max(t - t0, 0) / 900, 1);
      el.textContent = k < 1 ? money(to * (1 - Math.pow(1 - k, 4))) : text;
      if (k < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  });

  /* Tanlangan ichki bo'lim telefonda ko'rinib tursin */
  document.querySelectorAll('.subtabs a.on').forEach((a) => { const p = a.parentElement; p.scrollLeft = a.offsetLeft - p.clientWidth / 2 + a.offsetWidth / 2; });

  /* AI yordamchi */
  const fab = $('aiFab'), panel = $('aiPanel'), form = $('aiForm'), input = $('aiInput'), msgs = $('aiMessages');
  if (fab && panel) {
    const say = (cls, text) => {
      const d = document.createElement('div'); d.className = 'ai-msg ' + cls;
      if (text === null) d.append(...[0, 1, 2].map(() => document.createElement('i'))); else d.textContent = text;
      msgs.append(d); msgs.scrollTop = msgs.scrollHeight; return d;
    };
    fab.addEventListener('click', () => { panel.classList.toggle('open'); if (panel.classList.contains('open')) input.focus(); });
    window.askAiChip = (txt) => { input.value = txt; form.requestSubmit(); };
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const q = input.value.trim();
      if (!q) return;
      input.value = ''; say('user', q);
      const wait = say('bot wait', null);
      let answer = "Javob olinmadi. Internetni tekshirib, qayta yuboring.";
      try {
        const res = await fetch(window.APP.root + '/api/ai-chat', {
          method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': window.APP.csrf }, body: JSON.stringify({ question: q }),
        });
        answer = (await res.json()).answer || answer;
      } catch (err) { /* yuqoridagi matn ko'rsatiladi */ }
      wait.remove(); say('bot', answer);
    });
  }

  /* Ctrl+K qidiruv: strelkalar va Enter bilan ham ishlaydi */
  const modal = $('cmdModal'), cmd = $('cmdInput'), list = $('cmdList');
  if (modal) {
    let sel = 0, seq = 0;
    const mark = (i) => {
      const items = [...list.querySelectorAll('.cmd-item')];
      if (!items.length) return;
      sel = (i + items.length) % items.length;
      items.forEach((x, k) => x.classList.toggle('sel', k === sel)); items[sel].scrollIntoView({ block: 'nearest' });
    };
    const load = async (q) => {
      const my = ++seq;
      try {
        const res = await fetch(window.APP.root + '/api/quick-search?q=' + encodeURIComponent(q || ''));
        const items = (await res.json()).items || [];
        if (my !== seq) return;
        // Nomlar foydalanuvchi kiritgan matn: HTML sifatida emas, faqat matn sifatida qo'yiladi (XSS himoyasi)
        list.replaceChildren(...items.map((it) => {
          const a = document.createElement('a'), span = document.createElement('span'), small = document.createElement('small'), url = String(it.url || '');
          a.className = 'cmd-item'; a.href = url.startsWith('/') && !url.startsWith('//') ? url : '#';
          span.textContent = it.title || ''; small.textContent = it.sub || '';
          a.append(icon(String(it.icon || 'arrow-right').replace(/[^a-z0-9-]/g, '')), span, small); return a;
        }));
        if (!items.length) { const d = document.createElement('p'); d.className = 'empty'; d.textContent = 'Hech narsa topilmadi'; list.append(d); }
        mark(0);
      } catch (e) { /* internet yo'q: eski ro'yxat qoladi */ }
    };
    window.openCmd = () => { modal.classList.add('open'); cmd.value = ''; cmd.focus(); load(''); };
    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); modal.classList.contains('open') ? modal.classList.remove('open') : window.openCmd(); }
      else if (e.key === 'Escape') { modal.classList.remove('open'); document.querySelectorAll('.modal-backdrop.open').forEach((m) => m.classList.remove('open')); }
    });
    modal.addEventListener('click', (e) => { if (e.target === modal) modal.classList.remove('open'); });
    cmd.addEventListener('input', () => load(cmd.value));
    cmd.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown') { e.preventDefault(); mark(sel + 1); } else if (e.key === 'ArrowUp') { e.preventDefault(); mark(sel - 1); }
      else if (e.key === 'Enter') { const a = list.querySelector('.cmd-item.sel'); if (a) location.href = a.href; }
    });
  }

  /* Telefonda menyu tashqarisiga bosilsa yopiladi */
  const nav = $('navtoggle');
  if (nav) document.addEventListener('click', (e) => { if (nav.checked && !e.target.closest('.side, .burger, #navtoggle')) nav.checked = false; });
})();
