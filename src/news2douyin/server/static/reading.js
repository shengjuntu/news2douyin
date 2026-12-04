(() => {
  'use strict';
  const root = document.querySelector('[data-reading-focus], [data-daily-edition]');
  const resume = root?.querySelector('[data-reading-resume]');
  if (!resume) return;
  const note = root.querySelector('[data-reading-note]');
  const start = root.querySelector('[data-reading-start]');
  const focus = root.dataset.readingFocus;
  const day = root.dataset.dailyEdition;
  const list = focus ? 'focus.' + focus : 'daily.' + day;
  const placeKey = 'n2d.place.' + list;
  const legacyKey = 'news2douyin.daily.read.' + day;
  const dailyReadPrefix = 'n2d.read.' + list + '.';
  const url = new URL(location.href);
  const form = root.querySelector(focus ? '.focus-filters' : '.daily-dates');
  const onlyUnread = root.querySelector(focus ? '[name="unread"]' : '[data-daily-unread]');
  const cards = new Map();
  let storeAvailable = true;
  function load(key, fallback = '') {
    try { return localStorage.getItem(key) || fallback; }
    catch { storeAvailable = false; return fallback; }
  }
  function save(key, value) {
    try { localStorage.setItem(key, value); }
    catch { storeAvailable = false; note.textContent = '浏览器未能保存本次阅读位置。'; }
  }
  function json(key, fallback) {
    try { return JSON.parse(load(key)) ?? fallback; } catch { return fallback; }
  }
  const params = focus ? ['order', 'branch', 'day', 'date_basis', 'unread'] : ['group_by', 'sort_by'];
  function filters() {
    const values = {};
    for (const name of params) {
      const element = form?.elements.namedItem(name);
      if (element?.type === 'checkbox') values[name] = element.checked ? '1' : '0';
      else if (element) values[name] = element.value;
    }
    if (!focus) values.unread = onlyUnread.checked ? '1' : '0';
    return values;
  }
  if (day) onlyUnread.checked = load('n2d.unread.' + list) === '1';
  const appliedFilters = filters();
  let place = json(placeKey, null);
  if (!place && day) {
    const id = load(legacyKey);
    if (id) place = {id, filters: filters(), offset: 0};
  }
  const dailyRead = new Set();
  function keep(id) {
    place = {id, filters: appliedFilters, offset: Number(root.dataset.offset || 0)};
    save(placeKey, JSON.stringify(place));
    renderResume();
  }
  function renderResume() {
    resume.hidden = !place?.id;
    start.hidden = !place?.id;
    if (day) for (const [id, card] of cards) {
      card.querySelector('[data-reading-ordinal]').setAttribute('aria-pressed', String(id === place?.id));
    }
  }
  function goTo(id) {
    const card = cards.get(id);
    if (!card || card.hidden) return false;
    card.scrollIntoView({block:'start'});
    card.tabIndex = -1;
    card.focus({preventScroll:true});
    return true;
  }
  function resumeAt(saved, auto = false) {
    if (!saved?.id) return;
    if (focus) {
      const target = new URL(location.pathname, location.origin);
      target.searchParams.set('view', 'events');
      for (const name of params) if (saved.filters?.[name]) target.searchParams.set(name, saved.filters[name]);
      target.searchParams.set('offset', String(saved.offset || 0));
      target.searchParams.set('resume', saved.id);
      if (auto) location.replace(target);
      else location.assign(target);
      return;
    }
    const target = new URL('/radar', location.origin);
    target.searchParams.set('day', day);
    const different = params.some(name => saved.filters?.[name] && saved.filters[name] !== appliedFilters[name]);
    if (different) {
      for (const name of params) if (saved.filters?.[name]) target.searchParams.set(name, saved.filters[name]);
      target.hash = 'read-position';
      if (auto) location.replace(target);
      else location.assign(target);
      return;
    }
    const card = cards.get(saved.id);
    if (!card) { note.textContent = '上次读到的条目已不在本期。'; return; }
    let id = saved.id;
    if (card.hidden) {
      const keys = Array.from(cards.keys());
      const near = [...keys.slice(keys.indexOf(id) + 1), ...keys.slice(0, keys.indexOf(id)).reverse()];
      id = near.find(key => !cards.get(key).hidden);
    }
    if (id) goTo(id);
  }
  let readingInline = '';
  function filterDaily() {
    let available = 0;
    for (const [id, card] of cards) {
      card.hidden = onlyUnread.checked && dailyRead.has(id) && id !== readingInline;
      if (!dailyRead.has(id)) available++;
    }
    for (const heading of root.querySelectorAll('.daily-group-heading')) {
      let item = heading.nextElementSibling;
      while (item?.matches('article[hidden]')) item = item.nextElementSibling;
      heading.hidden = !item?.matches('article');
    }
    note.textContent = onlyUnread.checked ? '本期未读 ' + available + ' 条' : '';
  }
  function paint(card, read) {
    card.classList.toggle('is-read', read);
    const toggle = card.querySelector('[data-read-toggle]');
    toggle.setAttribute('aria-pressed', String(read));
    toggle.textContent = read ? '已读' : '未读';
    toggle.title = read ? '标为未读' : '标为已读';
  }
  async function mark(id, read, keepalive = false) {
    const card = cards.get(id);
    if (!focus) {
      if (read) dailyRead.add(id); else dailyRead.delete(id);
      try {
        if (read) localStorage.setItem(dailyReadPrefix + id, '1');
        else localStorage.removeItem(dailyReadPrefix + id);
      } catch { storeAvailable = false; }
      paint(card, read);
      filterDaily();
      if (!storeAvailable) note.textContent = '浏览器仅能在本页保留阅读状态。';
      return;
    }
    const response = await fetch('/api/focus/' + encodeURIComponent(focus) + '/reading', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({event:id, read}), keepalive
    });
    if (!response.ok) throw new Error();
    paint(card, read);
  }
  function showError() { note.textContent = '已读状态未能保存，请重试。'; }
  let opened = false;
  const members = focus ? Array.from(root.querySelectorAll('[data-read-key]'), link => link.closest('article'))
    : root.querySelectorAll('[data-daily-progress]');
  for (const card of members) {
    const id = focus ? card.querySelector('[data-read-key]').dataset.readKey : card.dataset.dailyProgress;
    cards.set(id, card);
    if (day && load(dailyReadPrefix + id) === '1') dailyRead.add(id);
    card.classList.add('read-item');
    const toggle = card.querySelector('[data-read-toggle]');
    paint(card, focus ? toggle.getAttribute('aria-pressed') === 'true' : dailyRead.has(id));
    toggle.addEventListener('click', async () => {
      const read = toggle.getAttribute('aria-pressed') !== 'true';
      toggle.disabled = true;
      keep(id);
      try {
        await mark(id, read);
        if (focus && onlyUnread.checked && read) resumeAt(place, true);
      } catch { showError(); }
      finally { toggle.disabled = false; }
    });
    const ordinal = card.querySelector('[data-reading-ordinal]');
    ordinal?.addEventListener('click', () => {
      opened = true;
      if (place?.id === id) {
        place = null;
        save(placeKey, 'null');
        save(legacyKey, '');
        renderResume();
        note.textContent = '已清除阅读位置。';
      } else {
        keep(id);
        note.textContent = '已记住第 ' + ordinal.dataset.readingOrdinal + ' 条。';
      }
    });
    function open(event) {
      if (event.type === 'auxclick' && event.button !== 1) return;
      opened = true;
      keep(id);
      if (toggle.getAttribute('aria-pressed') !== 'true') mark(id, true, true).catch(showError);
    }
    card.querySelectorAll('[data-read-open]').forEach(link => {
      if (focus) {
        const detail = new URL(link.href);
        const back = new URL(location.href);
        back.searchParams.set('view', 'events');
        back.searchParams.set('resume', id);
        back.searchParams.set('offset', root.dataset.offset);
        detail.searchParams.set('back', back.pathname + back.search);
        link.href = detail;
      }
      link.addEventListener('click', open);
      link.addEventListener('auxclick', open);
    });
    card.querySelector('details')?.addEventListener('toggle', event => {
      if (event.target.open) {
        if (day && onlyUnread.checked) readingInline = id;
        open(event);
      } else if (day && readingInline === id) {
        readingInline = '';
        filterDaily();
      }
    });
  }
  // Only write a position when the reader actually moves within the list.
  // Scrolling never changes read status and creates no server requests.
  let scrolled = false;
  window.addEventListener('scroll', () => { scrolled = true; }, {passive:true});
  for (const type of ['wheel', 'touchmove', 'keydown']) {
    window.addEventListener(type, () => { opened = false; }, {passive:true});
  }
  window.addEventListener('pagehide', () => {
    if (opened || !scrolled) return;
    const head = document.querySelector('body > header')?.getBoundingClientRect();
    const top = head && head.top <= 0 ? Math.max(0, head.bottom) : 0;
    for (const [id, card] of cards) {
      const rect = card.getBoundingClientRect();
      if (!card.hidden && rect.bottom > top + 2 && rect.top < innerHeight) { keep(id); break; }
    }
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    opened = false;
    if (focus && onlyUnread.checked && place?.id) { resumeAt(place, true); return; }
    if (place?.id) goTo(place.id);
  });
  window.addEventListener('storage', event => {
    if (event.key === placeKey) { place = json(placeKey, null); renderResume(); }
    if (day && event.key?.startsWith(dailyReadPrefix)) {
      const id = event.key.slice(dailyReadPrefix.length);
      if (event.newValue === '1') dailyRead.add(id); else dailyRead.delete(id);
      const card = cards.get(id);
      if (card) paint(card, dailyRead.has(id));
      filterDaily();
    }
  });
  resume.addEventListener('click', () => resumeAt(place));
  start.addEventListener('click', () => {
    opened = true;
    place = null;
    save(placeKey, 'null');
    if (day) save(legacyKey, '');
    location.assign(focus ? location.pathname + '?view=events&offset=0' : '/radar?day=' + day);
  });
  renderResume();
  if (!focus) {
    filterDaily();
    onlyUnread.addEventListener('change', () => {
      appliedFilters.unread = onlyUnread.checked ? '1' : '0';
      save('n2d.unread.' + list, appliedFilters.unread);
      filterDaily();
    });
  }
  if (root.dataset.positionKey) goTo(root.dataset.positionKey);
  else if (root.dataset.missingAnchor === '1') note.textContent = '上次读到的事件已不在当前列表，已回到附近一页。';
  else if (place?.id && !url.hash && [...url.searchParams.keys()].every(k => (focus ? ['view'] : ['day','source']).includes(k))) resumeAt(place, true);
  else if (day && place?.id && (url.hash === '#read-position' || performance.getEntriesByType('navigation')[0]?.type !== 'navigate')) resumeAt(place, true);
  else if (focus && place?.id && !url.searchParams.has('resume') && performance.getEntriesByType('navigation')[0]?.type === 'back_forward') resumeAt(place, true);
})();
