/* EzSpectrumEz dashboard — vanilla ES2020, no build step. */
'use strict';

const state = {
  view: 'overview',
  health: null,
  settings: null,
  meta: null,
  courses: [],
  tz: 'Asia/Kuala_Lumpur',
  calendar: { mode: 'month', cursor: null, types: [], course: '' },
  tasksFilter: 'open',
  drawer: null,
  loading: 0,
};

/* ----------------------------------------------------------------- utils */
function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key === 'dataset') Object.assign(node.dataset, value);
      else if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2).toLowerCase(), value);
      else node.setAttribute(key, value === true ? '' : value);
    }
  }
  for (const child of children.flat(4)) {
    if (child === null || child === undefined || child === false || child === '') continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const api = {
  async request(method, path, body, options = {}) {
    const init = { method, headers: {}, ...options };
    if (body instanceof FormData) {
      init.body = body;
    } else if (body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    const response = await fetch(path, init);
    let payload = null;
    const type = response.headers.get('content-type') || '';
    if (type.includes('json')) {
      payload = await response.json().catch(() => null);
    }
    if (!response.ok) {
      const message = (payload && (payload.error || payload.message)) || `Request failed (${response.status})`;
      const error = new Error(message);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    return payload;
  },
  get(path) { return this.request('GET', path); },
  post(path, body) { return this.request('POST', path, body === undefined ? {} : body); },
  patch(path, body) { return this.request('PATCH', path, body); },
  del(path) { return this.request('DELETE', path); },
};

function toast(message, kind = 'info') {
  const node = document.getElementById('toast');
  node.textContent = message;
  node.style.background = kind === 'error' ? 'var(--coral)' : kind === 'ok' ? 'var(--accent)' : '';
  node.style.color = kind === 'error' || kind === 'ok' ? '#fff' : '';
  node.classList.add('show');
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => node.classList.remove('show'), 4200);
}

function closeModal() {
  const host = document.getElementById('modal');
  host.hidden = true;
  host.replaceChildren();
  host.onclick = null;
}

function closeDrawer() {
  const host = document.getElementById('drawer');
  host.hidden = true;
  host.replaceChildren();
  state.drawer = null;
}

function openModal(title, body, actions) {
  const host = document.getElementById('modal');
  host.hidden = false;
  const modal = el('div', { class: 'modal', role: 'dialog', 'aria-modal': 'true' },
    el('div', null, el('h2', { text: title }), body && el('div', { style: 'margin-top:8px' }, body)),
    el('div', { class: 'actions' }, actions),
  );
  host.replaceChildren(el('div', { class: 'modal-wrap', onclick: (event) => { if (event.target === event.currentTarget) closeModal(); } }, modal));
  const focusable = modal.querySelector('input, textarea, button');
  if (focusable) focusable.focus();
  return modal;
}

function openDrawer(node) {
  const host = document.getElementById('drawer');
  host.hidden = false;
  host.replaceChildren(el('div', { class: 'drawer-wrap', onclick: (event) => { if (event.target === event.currentTarget) closeDrawer(); } },
    el('div', { class: 'drawer', role: 'dialog', 'aria-modal': 'true' }, node)));
  state.drawer = node;
}

/* ---------------------------------------------------------------- format */
function tz() { return state.tz || 'Asia/Kuala_Lumpur'; }

function dateKey(iso) {
  if (!iso) return null;
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return null;
  return new Intl.DateTimeFormat('en-CA', { timeZone: tz(), year: 'numeric', month: '2-digit', day: '2-digit' }).format(dt);
}

function fmtTime(iso) {
  if (!iso) return '';
  return new Intl.DateTimeFormat('en-GB', { timeZone: tz(), hour: '2-digit', minute: '2-digit' }).format(new Date(iso));
}

function fmtDay(iso, opts) {
  if (!iso) return '';
  return new Intl.DateTimeFormat('en-GB', { timeZone: tz(), weekday: 'short', day: 'numeric', month: 'short', ...opts }).format(new Date(iso));
}

function fmtDateTime(iso) {
  if (!iso) return '—';
  return `${fmtDay(iso, { weekday: 'short' })} · ${fmtTime(iso)}`;
}

function rel(iso) {
  if (!iso) return '';
  const diff = new Date(iso).getTime() - Date.now();
  const past = diff < 0;
  const mins = Math.round(Math.abs(diff) / 60000);
  let text;
  if (mins < 60) text = `${Math.max(1, mins)} min`;
  else if (mins < 1440) text = `${Math.round(mins / 60)} h`;
  else text = `${Math.round(mins / 1440)} d`;
  return past ? `${text} ago` : `in ${text}`;
}

function todayKey() { return dateKey(new Date().toISOString()); }

function keyToUTC(key) {
  const [y, m, d] = key.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d));
}

function addDays(key, days) {
  const base = keyToUTC(key);
  base.setUTCDate(base.getUTCDate() + days);
  return base.toISOString().slice(0, 10);
}

function monthStart(key) { return `${key.slice(0, 7)}-01`; }

function formatKey(key, opts) {
  return new Intl.DateTimeFormat('en-GB', { timeZone: 'UTC', ...opts }).format(keyToUTC(key));
}

function closingLabel(session) {
  const minutes = session.closes_in_minutes;
  if (minutes == null) return 'Closing time not published';
  if (minutes <= 0) return 'Closing window has passed — check Spectrum';
  if (minutes < 60) return `Closes in ${minutes} min`;
  return `Closes in ${Math.round(minutes / 60)} h`;
}

function eventIcon(type) {
  return { assignment: '📝', quiz: '🧠', test: '🧪', exam: '🎯', attendance: '📍', personal: '☑️', other: '•' }[type] || '•';
}

/* ------------------------------------------------------------------- nav */
const PAGE_META = {
  overview: { eyebrow: 'Overview', title: 'Today at a glance', sub: 'Attendance, deadlines and announcements from Spectrum, in one place.' },
  calendar: { eyebrow: 'Calendar', title: 'Academic calendar', sub: 'Every deadline, class and attendance window, grouped by course.' },
  tasks: { eyebrow: 'Tasks', title: 'Workload', sub: 'What is due, what is overdue, and what you have finished.' },
  courses: { eyebrow: 'Courses', title: 'Your courses', sub: 'Course deadlines, announcements, materials and attendance.' },
  attendance: { eyebrow: 'Attendance', title: 'Attendance sessions', sub: 'Monitored quietly in the background. Notifications stay off unless you turn them on.' },
  settings: { eyebrow: 'Settings', title: 'Settings', sub: 'Connections, notifications, attendance monitoring and calendar sync.' },
};

function bindNav() {
  document.getElementById('nav').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-view]');
    if (!button) return;
    location.hash = `#/${button.dataset.view}`;
  });
  document.getElementById('syncBtn').addEventListener('click', () => runSync());
  document.getElementById('telegramChip').addEventListener('click', () => { location.hash = '#/settings'; });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') { closeDrawer(); closeModal(); }
  });
}

function setHeader(view) {
  const meta = PAGE_META[view] || PAGE_META.overview;
  document.getElementById('pageEyebrow').textContent = meta.eyebrow;
  document.getElementById('pageTitle').textContent = meta.title;
  document.getElementById('pageSub').textContent = meta.sub;
  document.querySelectorAll('#nav button').forEach((button) => {
    button.classList.toggle('active', button.dataset.view === view);
  });
}

async function runSync() {
  const button = document.getElementById('syncBtn');
  button.disabled = true;
  button.textContent = 'Syncing…';
  try {
    await api.post('/api/sync');
    toast('Spectrum check started');
    for (let i = 0; i < 20; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      const status = await api.get('/api/sync/status');
      if (!status.scheduler.syncing) {
        const last = status.last_run || {};
        const stats = last.stats || {};
        if (last.ok) {
          toast(`Synced: ${stats.courses || 0} courses, ${stats.events || 0} new items`, 'ok');
        } else {
          toast(last.error || stats.skipped || 'Sync finished without data', 'error');
        }
        break;
      }
    }
    await refreshHealth();
    await renderView();
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    button.disabled = false;
    button.textContent = 'Sync Spectrum';
  }
}

/* ---------------------------------------------------------------- health */
async function refreshHealth() {
  try {
    state.health = await api.get('/api/health');
  } catch { /* server briefly unavailable */ }
  updateHealthUI();
}

function updateHealthUI() {
  const health = state.health;
  const dot = document.getElementById('connDot');
  const title = document.getElementById('connTitle');
  const detail = document.getElementById('connDetail');
  const chip = document.getElementById('telegramChip');
  if (!health) {
    dot.className = 'dot warn';
    title.textContent = 'Connecting…';
    detail.textContent = 'Waiting for the local server';
    return;
  }
  const spectrum = health.spectrum || {};
  const telegram = health.telegram || {};
  dot.className = `dot ${spectrum.ok ? 'ok' : spectrum.mode === 'none' ? '' : 'warn'}`;
  title.textContent = spectrum.ok ? 'Spectrum connected' : 'Spectrum not connected';
  detail.textContent = spectrum.detail || 'Open Settings to add a token or cookie';
  chip.replaceChildren(
    el('span', { class: `dot ${telegram.configured ? 'ok' : 'warn'}` }),
    document.createTextNode(telegram.configured ? (telegram.chats ? 'Telegram linked' : 'Telegram ready') : 'Telegram off'),
  );
  const counts = health.counts || {};
  const overdue = Number(counts.overdue || 0);
  const badge = document.getElementById('navOverdue');
  badge.hidden = overdue === 0;
  badge.textContent = String(overdue);
}

/* ------------------------------------------------------------------ boot */
async function boot() {
  bindNav();
  try {
    const settings = await api.get('/api/settings');
    state.settings = settings.settings;
    state.meta = settings;
    state.tz = settings.settings.timezone;
  } catch (error) {
    toast('Could not load settings — using defaults', 'error');
  }
  await refreshHealth();
  window.addEventListener('hashchange', route);
  await route();
  setInterval(refreshHealth, 60000);
}

async function route() {
  const requested = (location.hash.replace(/^#\/?/, '') || 'overview').split('?')[0];
  const view = PAGE_META[requested] ? requested : 'overview';
  state.view = view;
  setHeader(view);
  closeDrawer();
  await renderView();
}

async function renderView() {
  const host = document.getElementById('view');
  if (!state.settings) {
    try {
      const settings = await api.get('/api/settings');
      state.settings = settings.settings;
      state.meta = settings;
      state.tz = settings.settings.timezone;
    } catch { /* handled below */ }
  }
  host.replaceChildren(el('div', { class: 'card' }, el('div', { class: 'card-body' },
    el('div', { class: 'skeleton', style: 'height:18px;width:220px' }),
    el('div', { class: 'skeleton', style: 'height:13px;width:320px;margin-top:10px' }),
  )));
  try {
    const renderers = { overview: renderOverview, calendar: renderCalendar, tasks: renderTasks, courses: renderCourses, attendance: renderAttendance, settings: renderSettings };
    await (renderers[state.view] || renderOverview)(host);
  } catch (error) {
    host.replaceChildren(el('div', { class: 'card' }, el('div', { class: 'card-body' },
      el('div', { class: 'errbox', text: error.message || 'Something went wrong' }))));
  }
}

/* -------------------------------------------------------------- overview */
function statCard(label, value, hint, kind) {
  return el('div', { class: `card stat ${kind || ''}` },
    el('div', { class: 'label', text: label }),
    el('div', { class: 'value', text: String(value) }),
    hint && el('div', { class: 'hint', text: hint }),
  );
}

function eventRow(event, options = {}) {
  const when = event.due_at || event.starts_at;
  const row = el('li', {
    class: `item clickable ${event.completed ? 'done' : ''}`,
    onclick: () => openEvent(event),
  },
    el('div', { class: 'when' },
      el('b', { text: when ? formatKey(dateKey(when), { day: 'numeric', month: 'short' }) : '—' }),
      when ? fmtTime(when) : '',
    ),
    el('div', null,
      el('div', { class: 'title', text: event.title || 'Untitled' }),
      el('div', { class: 'meta' },
        [event.course_name, event.due_in && event.due_in !== 'completed' ? event.due_in : '', event.status === 'cancelled' ? 'cancelled' : '']
          .filter(Boolean).join(' · ')),
    ),
    el('div', { class: 'right' },
      el('span', { class: `tag ${event.type}${event.overdue ? ' overdue' : ''}`, text: event.overdue ? 'overdue' : (event.type_label || event.type || '') }),
      options.completable !== false ? completeButton(event) : null,
    ),
  );
  return row;
}

function completeButton(event) {
  const done = Boolean(event.completed);
  const button = el('button', {
    class: `check ${done ? 'done' : ''}`,
    type: 'button',
    title: done ? 'Mark as not done' : 'Mark as done',
    'aria-label': done ? 'Mark as not done' : 'Mark as done',
    onclick: async (clickEvent) => {
      clickEvent.stopPropagation();
      button.disabled = true;
      try {
        await api.patch(`/api/events/${encodeURIComponent(event.uid)}`, { completed: !done });
        toast(done ? 'Reopened' : 'Marked as done', 'ok');
        await renderView();
      } catch (error) {
        toast(error.message, 'error');
        button.disabled = false;
      }
    },
  }, '✓');
  return button;
}

function emptyState(title, detail, action) {
  return el('div', { class: 'empty' },
    el('div', { class: 'glyph', text: '◇' }),
    el('strong', { text: title }),
    el('div', { text: detail }),
    action || null,
  );
}

async function renderOverview(host) {
  const [data, attendance] = await Promise.all([
    api.get('/api/overview'),
    api.get('/api/attendance?include_closed=0').catch(() => ({ sessions: [] })),
  ]);
  state.overview = data;
  const counts = data.counts || {};
  const spectrumOk = data.connection && data.connection.spectrum && data.connection.spectrum.ok;
  const openSessions = attendance.sessions || [];

  document.getElementById('navAttendance').hidden = openSessions.length === 0;
  document.getElementById('navAttendance').textContent = String(openSessions.length);

  const stats = el('div', { class: 'grid stats' },
    statCard('Due in 7 days', counts.due_7d || 0, counts.due_7d ? 'Across all courses' : 'Nothing scheduled yet'),
    statCard('Overdue', counts.overdue || 0, counts.overdue ? 'Needs attention' : 'All clear', counts.overdue ? 'alert' : 'good'),
    statCard('Attendance open', openSessions.length, openSessions.length ? 'Submit from the Attendance tab' : 'Monitoring in the background', openSessions.length ? 'good' : ''),
    statCard('Courses', counts.courses || 0, counts.courses ? 'Tracked from Spectrum' : 'Connect Spectrum to begin'),
  );

  const todayCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' },
      el('h2', { text: 'Today' }),
      el('span', { class: 'meta', text: formatKey(todayKey(), { weekday: 'long', day: 'numeric', month: 'long' }) }),
    ),
    (data.today || []).length
      ? el('ul', { class: 'list' }, data.today.map((event) => eventRow(event)))
      : el('div', { class: 'card-body' }, emptyState('Nothing due today', spectrumOk ? 'Enjoy the gap — the calendar is up to date.' : 'Connect Spectrum so deadlines and attendance can be collected.')),
  );

  const workloadCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' }, el('h2', { text: 'Workload · next 7 days' })),
    el('div', { class: 'card-body' }, workloadBars(data.workload || [])),
  );

  const upcomingRows = (data.upcoming || []).slice(0, 7);
  const upcomingCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' },
      el('h2', { text: 'Next up' }),
      el('button', { class: 'btn ghost sm', type: 'button', text: 'Calendar →', onclick: () => { location.hash = '#/calendar'; } }),
    ),
    upcomingRows.length
      ? el('ul', { class: 'list' }, upcomingRows.map((event) => eventRow(event)))
      : el('div', { class: 'card-body' }, emptyState('No upcoming deadlines', 'Assignments and quizzes appear here as soon as Spectrum reports them.')),
  );

  const attendanceCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' },
      el('h2', { text: 'Attendance' }),
      el('button', { class: 'btn ghost sm', type: 'button', text: 'Open →', onclick: () => { location.hash = '#/attendance'; } }),
    ),
    openSessions.length
      ? el('ul', { class: 'list' }, openSessions.slice(0, 4).map((session) => el('li', {
        class: 'item clickable',
        onclick: () => { location.hash = '#/attendance'; },
      },
        el('div', { class: 'when' }, el('b', { text: session.closes_in_minutes != null && session.closes_in_minutes > 0 ? `${session.closes_in_minutes}m` : 'open' })),
        el('div', null,
          el('div', { class: 'title', text: session.name || 'Attendance session' }),
          el('div', { class: 'meta', text: [session.course_name, session.submission_status].filter(Boolean).join(' · ') }),
        ),
        el('div', { class: 'right' }, el('span', { class: 'pill open', text: 'open' })),
      )))
      : el('div', { class: 'card-body' }, emptyState('No open sessions', state.settings && state.settings.attendance_monitor
        ? 'Monitoring is on. Sessions appear here when Spectrum opens them — no Telegram ping unless you enable it.'
        : 'Attendance monitoring is switched off in Settings.')),
  );

  const announcements = data.announcements || [];
  const feedCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' }, el('h2', { text: 'Announcements' })),
    announcements.length
      ? el('ul', { class: 'list' }, announcements.slice(0, 5).map((item) => el('li', {
        class: 'item clickable',
        onclick: () => openAnnouncement(item),
      },
        el('div', { class: 'when' }, el('b', { text: item.published_at ? formatKey(dateKey(item.published_at), { day: 'numeric', month: 'short' }) : '—' })),
        el('div', null,
          el('div', { class: 'title', text: item.title }),
          el('div', { class: 'meta', text: item.course_name || '' }),
        ),
        el('div', { class: 'right' }, el('span', { class: 'tag', text: 'news' })),
      )))
      : el('div', { class: 'card-body' }, emptyState('No announcements yet', 'New lecturer posts are collected with each Spectrum check.')),
  );

  const changes = data.changes || [];
  const changeLabels = { due_at: 'Deadline', starts_at: 'Start time', ends_at: 'Closing time', title: 'Title' };
  const changesCard = changes.length ? el('section', { class: 'card' },
    el('div', { class: 'card-head' }, el('h2', { text: 'Schedule changes' })),
    el('ul', { class: 'list' }, changes.slice(0, 4).map((change) => el('li', { class: 'item' },
      el('div', { class: 'when' }, el('b', { text: change.detected_local || '' })),
      el('div', null,
        el('div', { class: 'title', text: change.title || 'Updated activity' }),
        el('div', { class: 'meta', text: `${changeLabels[change.field] || change.field} changed` }),
      ),
      el('div', { class: 'right' }, el('span', { class: 'tag', text: 'changed' })),
    ))),
  ) : null;

  host.replaceChildren(
    stats,
    el('div', { class: 'split' },
      el('div', { class: 'stack' }, todayCard, upcomingCard, changesCard),
      el('div', { class: 'stack' }, workloadCard, attendanceCard, feedCard),
    ),
  );
}

function workloadBars(rows) {
  if (!rows.length) return el('div', { class: 'hint', text: 'No data yet.' });
  const max = Math.max(1, ...rows.map((row) => row.count));
  return el('div', { class: 'bars' }, rows.map((row) => {
    const height = row.count ? Math.max(8, Math.round((row.count / max) * 60)) : 4;
    return el('div', { class: `bar ${row.count ? 'hot' : ''}` },
      el('div', { class: 'track' }, el('div', { class: 'fill', style: `height:${height}px`, title: `${row.count} due` })),
      el('b', { text: row.count ? String(row.count) : '' }),
      el('span', { text: formatKey(row.date, { weekday: 'short' }) }),
    );
  }));
}

function openAnnouncement(item) {
  openDrawer(el('div', { style: 'display:grid;gap:16px' },
    el('header', null,
      el('div', null,
        el('div', { class: 'kicker', text: item.course_name || 'Announcement' }),
        el('h2', { text: item.title || 'Announcement' }),
      ),
      el('button', { class: 'btn ghost sm', type: 'button', text: 'Close', onclick: closeDrawer }),
    ),
    el('div', { class: 'hint', text: [item.author, item.published_at ? fmtDateTime(item.published_at) : ''].filter(Boolean).join(' · ') }),
    el('div', { class: 'body-text', text: item.body || 'No message body was captured.' }),
    item.url ? el('div', null, el('a', { href: item.url, target: '_blank', rel: 'noreferrer', text: 'Open in Spectrum ↗' })) : null,
  ));
}

/* ---------------------------------------------------------------- drawer */
function openEvent(event) {
  const when = event.due_at || event.starts_at;
  const actions = [];
  actions.push(el('button', {
    class: 'btn primary sm', type: 'button', text: event.completed ? 'Reopen task' : 'Mark as done',
    onclick: async () => {
      try {
        await api.patch(`/api/events/${encodeURIComponent(event.uid)}`, { completed: !event.completed });
        closeDrawer();
        toast(event.completed ? 'Reopened' : 'Marked as done', 'ok');
        await renderView();
      } catch (error) { toast(error.message, 'error'); }
    },
  }));
  if (event.source === 'manual' || event.source === 'personal') {
    actions.push(el('button', {
      class: 'btn danger sm', type: 'button', text: 'Delete',
      onclick: async () => {
        try {
          await api.del(`/api/events/${encodeURIComponent(event.uid)}`);
          closeDrawer();
          toast('Task deleted', 'ok');
          await renderView();
        } catch (error) { toast(error.message, 'error'); }
      },
    }));
  }
  if (event.url) {
    actions.push(el('a', { class: 'btn sm', href: event.url, target: '_blank', rel: 'noreferrer', text: 'Open in Spectrum ↗' }));
  }

  openDrawer(el('div', { style: 'display:grid;gap:18px' },
    el('header', null,
      el('div', null,
        el('div', { class: 'kicker', text: event.course_name || 'Academic item' }),
        el('h2', { text: event.title || 'Untitled' }),
      ),
      el('button', { class: 'btn ghost sm', type: 'button', text: 'Close', onclick: closeDrawer }),
    ),
    el('div', { class: 'chips' },
      el('span', { class: `tag ${event.type}`, text: event.type_label || event.type }),
      event.status === 'cancelled' ? el('span', { class: 'tag', text: 'cancelled' }) : null,
      event.overdue ? el('span', { class: 'tag overdue', text: 'overdue' }) : null,
      event.revision > 1 ? el('span', { class: 'tag', text: `changed ${event.revision - 1}×` }) : null,
    ),
    el('dl', null,
      el('dt', { text: 'Due' }), el('dd', { text: when ? `${fmtDay(when, { weekday: 'long' })} · ${fmtTime(when)} (${rel(when)})` : 'No date' }),
      el('dt', { text: 'Starts' }), el('dd', { text: event.starts_at ? fmtDateTime(event.starts_at) : '—' }),
      el('dt', { text: 'Course' }), el('dd', { text: event.course_name || 'Personal' }),
      el('dt', { text: 'Source' }), el('dd', { text: event.source === 'spectrum' ? 'Spectrum' : event.source === 'ics' ? 'Imported calendar' : 'Added by you' }),
    ),
    event.description ? el('div', { class: 'body-text', text: event.description }) : null,
    el('div', { class: 'row-actions' }, actions),
  ));
}

/* -------------------------------------------------------------- calendar */
async function renderCalendar(host) {
  const cal = state.calendar;
  if (!cal.cursor) cal.cursor = todayKey();
  const mode = cal.mode;
  const anchor = cal.cursor;

  let rangeStart = mode === 'day' ? anchor : anchor;
  let days = 1;
  if (mode === 'week') {
    const weekday = (keyToUTC(anchor).getUTCDay() + 6) % 7;
    rangeStart = addDays(anchor, -weekday);
    days = 7;
  } else if (mode === 'month') {
    const first = monthStart(anchor);
    const offset = (keyToUTC(first).getUTCDay() + 6) % 7;
    rangeStart = addDays(first, -offset);
    days = 42;
  }
  const rangeEnd = addDays(rangeStart, days - 1);

  const params = new URLSearchParams({
    from: new Date(`${addDays(rangeStart, -1)}T00:00:00Z`).toISOString(),
    to: new Date(`${addDays(rangeEnd, 1)}T23:59:59Z`).toISOString(),
    limit: '1000',
  });
  if (cal.course) params.set('course_id', cal.course);
  if (cal.types.length) params.set('types', cal.types.join(','));
  const data = await api.get(`/api/events?${params.toString()}`);
  const events = data.events || [];

  if (!state.courses.length) {
    const courses = await api.get('/api/courses').catch(() => ({ courses: [] }));
    state.courses = courses.courses || [];
  }

  const grouped = new Map();
  for (const event of events) {
    const key = dateKey(event.due_at || event.starts_at);
    if (!key) continue;
    if (!grouped.has(key)) grouped.set(key, []);
    grouped.get(key).push(event);
  }

  const label = mode === 'month'
    ? formatKey(monthStart(anchor), { month: 'long', year: 'numeric' })
    : mode === 'week'
      ? `${formatKey(rangeStart, { day: 'numeric', month: 'short' })} – ${formatKey(rangeEnd, { day: 'numeric', month: 'short', year: 'numeric' })}`
      : formatKey(anchor, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });

  const step = mode === 'month' ? 30 : mode === 'week' ? 7 : 1;
  const shift = (direction) => {
    if (mode === 'month') {
      const base = keyToUTC(monthStart(anchor));
      base.setUTCMonth(base.getUTCMonth() + direction);
      cal.cursor = base.toISOString().slice(0, 10);
    } else {
      cal.cursor = addDays(anchor, direction * step);
    }
    renderView();
  };

  const toolbar = el('div', { class: 'toolbar' },
    el('button', { class: 'btn sm', type: 'button', text: '‹', 'aria-label': 'Previous', onclick: () => shift(-1) }),
    el('button', { class: 'btn sm', type: 'button', text: 'Today', onclick: () => { cal.cursor = todayKey(); renderView(); } }),
    el('button', { class: 'btn sm', type: 'button', text: '›', 'aria-label': 'Next', onclick: () => shift(1) }),
    el('strong', { style: 'font-size:15px;margin-left:6px', text: label }),
    el('div', { class: 'spacer' }),
    el('div', { class: 'seg' }, ['day', 'week', 'month'].map((m) => el('button', {
      class: m === mode ? 'active' : '', type: 'button', text: m[0].toUpperCase() + m.slice(1),
      onclick: () => { cal.mode = m; renderView(); },
    }))),
    el('select', {
      'aria-label': 'Filter by course', onchange: (event) => { cal.course = event.target.value; renderView(); },
    },
      el('option', { value: '', text: 'All courses' }),
      state.courses.map((course) => el('option', { value: course.id, text: course.fullname, selected: cal.course === course.id })),
    ),
  );

  const typeChips = el('div', { class: 'chips', style: 'margin-bottom:14px' },
    [['assignment', 'Assignments'], ['quiz', 'Quizzes'], ['test', 'Tests'], ['exam', 'Exams'], ['attendance', 'Attendance'], ['personal', 'Personal']].map(([type, text]) => el('button', {
      class: `chip-toggle ${cal.types.includes(type) ? 'active' : ''}`,
      type: 'button',
      onclick: () => {
        cal.types = cal.types.includes(type) ? cal.types.filter((t) => t !== type) : [...cal.types, type];
        renderView();
      },
    }, text)),
    el('button', {
      class: 'chip-toggle', type: 'button', text: 'Clear',
      onclick: () => { cal.types = []; cal.course = ''; renderView(); },
    }),
  );

  let body;
  if (mode === 'month') body = monthGrid(rangeStart, grouped, monthStart(anchor).slice(0, 7));
  else if (mode === 'week') body = weekGrid(rangeStart, grouped);
  else body = dayAgenda(anchor, grouped.get(anchor) || []);

  host.replaceChildren(
    toolbar,
    typeChips,
    el('section', { class: 'card', style: 'overflow:hidden' }, body),
    el('p', { class: 'hint', style: 'margin-top:12px', text: `${events.length} item${events.length === 1 ? '' : 's'} in view · times shown in ${tz()}` }),
  );
}

function monthGrid(rangeStart, grouped, monthKey) {
  const weekdays = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const table = el('table', { class: 'month' },
    el('thead', null, el('tr', null, weekdays.map((day) => el('th', { text: day })))),
  );
  const body = el('tbody');
  let cursor = rangeStart;
  for (let week = 0; week < 6; week += 1) {
    const row = el('tr');
    for (let day = 0; day < 7; day += 1) {
      const key = cursor;
      const items = grouped.get(key) || [];
      const isToday = key === todayKey();
      const inMonth = key.slice(0, 7) === monthKey;
      const cell = el('td', { class: `${isToday ? 'today' : ''} ${inMonth ? '' : 'out'}` },
        el('div', { class: 'daynum' }, el('span', { text: String(Number(key.slice(8, 10))) }), el('span', { text: items.length ? String(items.length) : '' })),
        items.slice(0, 3).map((event) => el('button', {
          class: `evt ${event.type}`,
          type: 'button',
          title: `${event.title}${event.due_at ? ` · ${fmtTime(event.due_at)}` : ''}`,
          onclick: () => openEvent(event),
        }, el('span', { class: 'pip' }), el('span', { text: event.title }))),
        items.length > 3 ? el('div', { class: 'more', text: `+${items.length - 3} more` }) : null,
      );
      row.append(cell);
      cursor = addDays(cursor, 1);
    }
    body.append(row);
  }
  return el('div', null, table.append(body) || table);
}

function weekGrid(rangeStart, grouped) {
  const grid = el('div', { class: 'week' });
  for (let i = 0; i < 7; i += 1) {
    const key = addDays(rangeStart, i);
    const items = grouped.get(key) || [];
    const column = el('div', { class: `col ${key === todayKey() ? 'today' : ''}` },
      el('div', { class: 'head' },
        el('span', { text: formatKey(key, { weekday: 'short' }) }),
        el('b', { text: formatKey(key, { day: 'numeric' }) }),
      ),
      el('div', { class: 'slots' },
        items.length
          ? items.map((event) => el('button', {
            class: `slot ${event.type} ${event.completed ? 'done' : ''}`,
            type: 'button',
            onclick: () => openEvent(event),
          },
            el('b', { text: event.title }),
            el('span', { text: [event.due_at ? fmtTime(event.due_at) : '', event.course_name].filter(Boolean).join(' · ') }),
          ))
          : el('div', { class: 'hint', style: 'padding:4px', text: '—' }),
      ),
    );
    grid.append(column);
  }
  return el('div', null, el('div', { class: 'card-head' }, el('h2', { text: 'Week' })), grid);
}

function dayAgenda(key, items) {
  return el('div', null,
    el('div', { class: 'card-head' },
      el('h2', { text: formatKey(key, { weekday: 'long', day: 'numeric', month: 'long' }) }),
      el('span', { class: 'meta', text: `${items.length} item${items.length === 1 ? '' : 's'}` }),
    ),
    items.length
      ? el('ul', { class: 'list' }, items.map((event) => eventRow(event)))
      : el('div', { class: 'card-body' }, emptyState('Nothing scheduled', 'Use Tasks to add a personal reminder for this day.')),
  );
}

/* ----------------------------------------------------------------- tasks */
async function renderTasks(host) {
  const [all, courses] = await Promise.all([
    api.get('/api/events?types=assignment,quiz,test,exam,personal&limit=1000'),
    api.get('/api/courses').catch(() => ({ courses: [] })),
  ]);
  state.courses = courses.courses || [];
  const events = all.events || [];
  const open = events.filter((event) => !event.completed && event.status !== 'cancelled');
  const done = events.filter((event) => event.completed);
  const overdue = open.filter((event) => event.overdue);
  const today = open.filter((event) => dateKey(event.due_at) === todayKey());
  const weekEnd = addDays(todayKey(), 7);
  const week = open.filter((event) => {
    const key = dateKey(event.due_at);
    return key && key > todayKey() && key <= weekEnd;
  });
  const later = open.filter((event) => {
    const key = dateKey(event.due_at);
    return !event.overdue && key !== todayKey() && (!key || key > weekEnd);
  });
  const undated = open.filter((event) => !event.due_at);

  const groups = [
    ['Overdue', overdue, 'alert'],
    ['Today', today],
    ['Next 7 days', week],
    ['Later', [...later, ...undated]],
    ['Completed', done, 'muted'],
  ];

  const form = el('form', {
    class: 'card',
    onsubmit: async (event) => {
      event.preventDefault();
      const titleInput = form.querySelector('input[name="title"]');
      const dueInput = form.querySelector('input[name="due"]');
      const courseSelect = form.querySelector('select[name="course"]');
      const title = titleInput.value.trim();
      if (!title) return;
      try {
        const due = dueInput.value ? new Date(dueInput.value).toISOString() : null;
        await api.post('/api/events', {
          title,
          due_at: due,
          course_id: courseSelect.value || null,
          course_name: courseSelect.value ? (state.courses.find((c) => c.id === courseSelect.value) || {}).fullname : 'Personal',
        });
        titleInput.value = '';
        dueInput.value = '';
        toast('Task added', 'ok');
        await renderView();
      } catch (error) { toast(error.message, 'error'); }
    },
  },
    el('div', { class: 'card-head' }, el('h2', { text: 'Add a personal task' }), el('span', { class: 'meta', text: 'Only visible to you' })),
    el('div', { class: 'card-body' },
      el('div', { class: 'inline-form' },
        el('input', { type: 'text', name: 'title', placeholder: 'e.g. Print lab report', 'aria-label': 'Task title', required: true }),
        el('input', { type: 'datetime-local', name: 'due', 'aria-label': 'Due date' }),
        el('select', { name: 'course', 'aria-label': 'Course' },
          el('option', { value: '', text: 'Personal' }),
          state.courses.map((course) => el('option', { value: course.id, text: course.fullname })),
        ),
        el('button', { class: 'btn primary', type: 'submit', text: 'Add task' }),
      ),
    ),
  );

  const summary = el('div', { class: 'grid stats' },
    statCard('Open', open.length, 'Assignments, quizzes, tasks'),
    statCard('Overdue', overdue.length, overdue.length ? 'Clear these first' : 'Nothing late', overdue.length ? 'alert' : 'good'),
    statCard('This week', week.length + today.length, 'Due in the next seven days'),
    statCard('Completed', done.length, 'Marked done in EzSpectrumEz', 'good'),
  );

  const groupNodes = groups.map(([label, items, kind]) => el('section', { class: 'card' },
    el('div', { class: 'card-head' },
      el('h2', { text: label }),
      el('span', { class: 'meta', text: `${items.length}` }),
    ),
    items.length
      ? el('ul', { class: 'list' }, items.map((event) => eventRow(event)))
      : el('div', { class: 'card-body' }, el('div', { class: 'hint', text: kind === 'alert' ? 'Nothing overdue.' : 'Nothing here.' })),
  ));

  host.replaceChildren(summary, form, el('div', { class: 'stack', style: 'margin-top:16px' }, groupNodes));
}

/* --------------------------------------------------------------- courses */
async function renderCourses(host) {
  const data = await api.get('/api/courses');
  state.courses = data.courses || [];
  if (!state.courses.length) {
    host.replaceChildren(el('div', { class: 'card' }, el('div', { class: 'card-body' },
      emptyState(
        'No courses stored yet',
        (state.health && state.health.spectrum && state.health.spectrum.mode !== 'none')
          ? 'Courses appear after the next successful Spectrum sync.'
          : 'Connect Spectrum with a web-service token (Settings) or import an .ics calendar export.',
        el('button', { class: 'btn primary sm', type: 'button', text: 'Open settings', onclick: () => { location.hash = '#/settings'; } }),
      ))));
    return;
  }
  const grid = el('div', { class: 'course-grid' }, state.courses.map((course) => el('article', {
    class: 'card course',
    onclick: () => openCourse(course),
    tabindex: '0',
    onkeydown: (event) => { if (event.key === 'Enter') openCourse(course); },
  },
    el('div', null,
      el('div', { class: 'code', text: course.shortname || course.id }),
      el('h3', { text: course.fullname || 'Course' }),
    ),
    el('div', { class: 'facts' },
      el('span', { text: `${course.open_items || 0} open` }),
      course.overdue ? el('span', { text: `${course.overdue} overdue` }) : null,
      course.attendance_open ? el('span', { text: `${course.attendance_open} attendance` }) : null,
      course.announcements ? el('span', { text: `${course.announcements} announcement${course.announcements === 1 ? '' : 's'}` }) : null,
      course.materials ? el('span', { text: `${course.materials} file${course.materials === 1 ? '' : 's'}` }) : null,
    ),
    el('div', { class: 'next', text: course.next_due ? `Next due ${fmtDateTime(course.next_due)}` : 'No upcoming deadline' }),
  )));
  host.replaceChildren(grid);
}

async function openCourse(course) {
  let detail;
  try {
    detail = await api.get(`/api/courses/${encodeURIComponent(course.id)}`);
  } catch (error) {
    toast(error.message, 'error');
    return;
  }
  const events = (detail.events || []).filter((event) => event.status !== 'cancelled');
  const announcements = detail.announcements || [];
  const materials = detail.materials || [];
  const sessions = detail.attendance || [];
  openDrawer(el('div', { style: 'display:grid;gap:18px' },
    el('header', null,
      el('div', null,
        el('div', { class: 'kicker', text: course.shortname || 'Course' }),
        el('h2', { text: detail.fullname || 'Course' }),
      ),
      el('button', { class: 'btn ghost sm', type: 'button', text: 'Close', onclick: closeDrawer }),
    ),
    el('div', { class: 'chips' },
      el('span', { class: 'tag', text: `${events.filter((e) => !e.completed).length} open` }),
      sessions.filter((s) => s.status === 'open').length ? el('span', { class: 'tag attendance', text: `${sessions.filter((s) => s.status === 'open').length} attendance open` }) : null,
      announcements.length ? el('span', { class: 'tag', text: `${announcements.length} announcements` }) : null,
    ),
    el('section', null,
      el('h4', { style: 'font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-bottom:8px', text: 'Deadlines' }),
      events.length
        ? el('ul', { class: 'list', style: 'border:1px solid var(--line);border-radius:10px;overflow:hidden' },
          events.slice(0, 12).map((event) => el('li', {
            class: 'item clickable',
            style: 'grid-template-columns:minmax(0,1fr) auto;padding:9px 12px',
            onclick: () => openEvent(event),
          },
            el('div', null, el('div', { class: 'title', text: event.title }), el('div', { class: 'meta', text: event.due_at ? fmtDateTime(event.due_at) : 'No date' })),
            el('span', { class: `tag ${event.type}`, text: event.type_label }),
          )))
        : el('p', { class: 'hint', text: 'No items stored for this course.' }),
    ),
    el('section', null,
      el('h4', { style: 'font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-bottom:8px', text: 'Materials' }),
      materials.length
        ? el('div', { style: 'display:grid;gap:6px' }, materials.slice(0, 12).map((item) => el('a', {
          href: item.url, target: '_blank', rel: 'noreferrer', style: 'font-size:12.5px',
        }, `${item.name}`, item.section ? el('span', { class: 'muted', text: ` · ${item.section}` }) : '')))
        : el('p', { class: 'hint', text: 'No learning materials captured yet.' }),
    ),
    el('section', null,
      el('h4', { style: 'font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-bottom:8px', text: 'Announcements' }),
      announcements.length
        ? el('div', { style: 'display:grid;gap:10px' }, announcements.slice(0, 4).map((item) => el('div', null,
          el('div', { class: 'title', text: item.title }),
          el('div', { class: 'meta', text: `${item.published_at ? fmtDateTime(item.published_at) : ''} · ${(item.body || '').slice(0, 140)}` }),
        )))
        : el('p', { class: 'hint', text: 'No announcements captured.' }),
    ),
  ));
}

/* ------------------------------------------------------------ attendance */
async function renderAttendance(host) {
  const data = await api.get('/api/attendance?include_closed=1');
  const sessions = data.sessions || [];
  const open = sessions.filter((session) => session.status === 'open');
  const closed = sessions.filter((session) => session.status !== 'open');
  const monitoring = state.settings ? state.settings.attendance_monitor : true;
  const notify = state.settings ? state.settings.attendance_notify : false;

  const banner = el('div', { class: `okbox`, style: 'margin-bottom:16px' },
    monitoring
      ? `Monitoring is on · attendance notifications are ${notify ? 'on' : 'off (default)'} · checked every ${state.settings ? state.settings.monitor_interval_minutes : 10} minutes`
      : 'Attendance monitoring is off. EzSpectrumEz will not check Spectrum for new sessions.');

  const openCards = open.map((session) => el('article', { class: 'card session' },
    el('div', { class: 'head' },
      el('div', null,
        el('h3', { text: session.name || 'Attendance session' }),
        el('p', { class: 'sub muted', text: session.course_name || '' }),
      ),
      el('span', { class: `pill ${session.status}`, text: session.status }),
    ),
    el('div', { class: 'status' },
      el('span', { text: closingLabel(session) }),
      el('span', { text: '·' }),
      el('span', { text: `Your status: ${session.submission_status.replace(/_/g, ' ')}` }),
    ),
    session.submission_message ? el('div', { class: 'hint', text: session.submission_message }) : null,
    el('div', { class: 'actions' },
      el('button', { class: 'btn primary sm', type: 'button', text: 'Submit attendance…', onclick: () => openAttendanceFlow(session) }),
      el('button', { class: 'btn sm', type: 'button', text: 'Ignore', onclick: async () => {
        try { await api.post(`/api/attendance/${session.id}/ignore`); toast('Hidden from the open list'); await renderView(); }
        catch (error) { toast(error.message, 'error'); }
      } }),
      session.url ? el('a', { class: 'btn sm', href: session.url, target: '_blank', rel: 'noreferrer', text: 'Open in Spectrum ↗' }) : null,
    ),
  ));

  const historyRows = closed.length ? el('table', { class: 'table' },
    el('thead', null, el('tr', null, ['Session', 'Course', 'Seen', 'Status'].map((head) => el('th', { text: head })))),
    el('tbody', null, closed.slice(0, 40).map((session) => el('tr', null,
      el('td', null, el('div', { class: 'title', text: session.name || 'Session' }), session.url ? el('a', { href: session.url, target: '_blank', rel: 'noreferrer', style: 'font-size:11.5px', text: 'Spectrum ↗' }) : null),
      el('td', { text: session.course_name || '—' }),
      el('td', { text: session.opens_at ? fmtDateTime(session.opens_at) : (session.first_seen_at ? fmtDateTime(session.first_seen_at) : '—') }),
      el('td', null, el('span', { class: `pill ${session.submission_status}`, text: session.submission_status.replace(/_/g, ' ') })),
    ))),
  ) : el('div', { class: 'card-body' }, el('div', { class: 'hint', text: 'No past sessions recorded yet.' }));

  host.replaceChildren(
    banner,
    open.length
      ? el('div', { class: 'stack', style: 'margin-bottom:16px' }, openCards)
      : el('div', { class: 'card', style: 'margin-bottom:16px' }, el('div', { class: 'card-body' },
        emptyState('No attendance session open', monitoring
          ? 'When a lecturer opens attendance, the session appears here. You will not get a Telegram ping unless you enable attendance alerts.'
          : 'Turn monitoring on in Settings to detect sessions automatically.'))),
    el('section', { class: 'card' },
      el('div', { class: 'card-head' }, el('h2', { text: 'Session history' }), el('span', { class: 'meta', text: `${closed.length} closed` })),
      historyRows,
    ),
  );
}

async function openAttendanceFlow(session) {
  let detail = { inspection: null, error: null };
  try { detail = await api.get(`/api/attendance/${session.id}`); } catch (error) { detail.error = error.message; }
  const inspection = detail.inspection || {};
  const needsPassword = Boolean(inspection.needs_password);
  const needsQr = Boolean(inspection.needs_qr);
  const available = inspection.has_status_field !== false && !detail.error;
  const passwordInput = el('input', { type: 'password', placeholder: 'Session password from the lecturer', style: 'width:100%' });
  const qrInput = el('input', { type: 'text', placeholder: 'QR code / code text', style: 'width:100%' });
  const confirmBox = el('input', { type: 'checkbox', id: 'confirm-presence' });
  const body = el('div', { style: 'display:grid;gap:12px' },
    el('p', { class: 'muted', text: `${session.course_name || ''} · ${session.name || 'Attendance session'}` }),
    detail.error ? el('div', { class: 'errbox', text: detail.error }) : null,
    !detail.error && !available ? el('div', { class: 'warnbox', text: 'Spectrum does not expose a self-record form for this session. Use the official attendance page (QR, password or roll call).' }) : null,
    needsPassword ? el('label', { style: 'display:grid;gap:5px' }, el('span', { class: 'hint', text: 'This session needs the lecturer’s password' }), passwordInput) : null,
    needsQr ? el('label', { style: 'display:grid;gap:5px' }, el('span', { class: 'hint', text: 'Scan or paste the QR code content' }), qrInput) : null,
    el('label', { style: 'display:flex;gap:9px;align-items:flex-start;font-size:12.5px' },
      confirmBox,
      el('span', { text: 'I confirm I am physically attending this class right now. EzSpectrumEz cannot verify my presence, and I will not submit on behalf of anyone else.' }),
    ),
    el('div', { class: 'warnbox', text: 'EzSpectrumEz never submits attendance automatically. This action is a single request that Spectrum may reject.' }),
  );
  const submit = el('button', {
    class: 'btn primary', type: 'button', text: 'Confirm and submit',
    onclick: async () => {
      if (!confirmBox.checked) { toast('Tick the confirmation first', 'error'); return; }
      submit.disabled = true;
      submit.textContent = 'Submitting…';
      try {
        const result = await api.post(`/api/attendance/${session.id}/submit`, {
          confirm: true,
          password: needsPassword ? passwordInput.value : undefined,
          qr: needsQr ? qrInput.value : undefined,
        });
        closeModal();
        toast(result.message, result.ok ? 'ok' : 'error');
        await renderView();
      } catch (error) {
        submit.disabled = false;
        submit.textContent = 'Confirm and submit';
        toast(error.message, 'error');
      }
    },
  });
  openModal('Submit attendance', body, [
    el('button', { class: 'btn ghost', type: 'button', text: 'Cancel', onclick: closeModal }),
    submit,
  ]);
}

/* -------------------------------------------------------------- settings */
function toggleField(key, label, description) {
  const checked = Boolean(state.settings[key]);
  const input = el('input', { type: 'checkbox', checked, 'aria-label': label, onchange: async (event) => {
    const value = event.target.checked;
    try {
      const result = await api.patch('/api/settings', { [key]: value });
      state.settings = result.settings;
      toast(`${label} ${value ? 'enabled' : 'disabled'}`, 'ok');
    } catch (error) {
      event.target.checked = !value;
      toast(error.message, 'error');
    }
  } });
  return el('div', { class: 'field' },
    el('div', { class: 'copy' }, el('b', { text: label }), description ? el('span', { text: description }) : null),
    el('div', { class: 'control' }, el('label', { class: 'switch' }, input, el('span', { class: 'track' }))),
  );
}

async function renderSettings(host) {
  const [settings, spectrum, telegram, google] = await Promise.all([
    api.get('/api/settings'),
    api.get('/api/spectrum/status'),
    api.get('/api/telegram/status'),
    api.get('/api/google/status').catch(() => ({ configured: false, connected: false })),
  ]);
  state.settings = settings.settings;
  state.meta = settings;

  /* --- Spectrum ----------------------------------------------------- */
  const tokenInput = el('input', { type: 'password', placeholder: 'Moodle web-service token', style: 'flex:1 1 260px' });
  const cookieInput = el('input', { type: 'password', placeholder: 'MoodleSession cookie value', style: 'flex:1 1 260px' });
  const spectrumCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' },
      el('h2', { text: 'Spectrum connection' }),
      el('span', { class: `pill ${spectrum.state.ok ? 'open' : ''}`, text: spectrum.state.ok ? 'connected' : spectrum.mode === 'none' ? 'not connected' : 'unverified' }),
    ),
    el('div', { class: 'card-body', style: 'display:grid;gap:12px' },
      el('p', { class: 'hint', text: spectrum.state.detail || '' }),
      el('p', { class: 'hint', text: `Base URL: ${spectrum.base_url} · mode: ${spectrum.mode} · ${settings.protection === 'fernet' ? 'credentials encrypted at rest (Fernet)' : 'credentials obfuscated only — install cryptography for real encryption'}` }),
      el('div', { class: 'inline-form' },
        tokenInput,
        cookieInput,
        el('button', { class: 'btn primary', type: 'button', text: 'Save & test', onclick: async (event) => {
          const button = event.target;
          button.disabled = true;
          try {
            const body = {};
            if (tokenInput.value.trim()) body.token = tokenInput.value.trim();
            if (cookieInput.value.trim()) body.cookie = cookieInput.value.trim();
            if (!Object.keys(body).length) { toast('Enter a token or cookie first', 'error'); return; }
            const result = await api.post('/api/spectrum/credentials', body);
            toast(result.state.detail || 'Credential stored', result.ok ? 'ok' : 'error');
            await refreshHealth();
            await renderView();
          } catch (error) { toast(error.message, 'error'); }
          finally { button.disabled = false; }
        } }),
        el('button', { class: 'btn', type: 'button', text: 'Test connection', onclick: async () => {
          try { const result = await api.post('/api/spectrum/test'); toast(result.state.detail, result.ok ? 'ok' : 'error'); await refreshHealth(); }
          catch (error) { toast(error.message, 'error'); }
        } }),
        el('button', { class: 'btn danger', type: 'button', text: 'Disconnect', onclick: async () => {
          try { await api.del('/api/spectrum/credentials'); toast('Credential removed'); await refreshHealth(); await renderView(); }
          catch (error) { toast(error.message, 'error'); }
        } }),
      ),
      el('p', { class: 'hint', text: 'Token mode uses the documented Moodle web services (courses, assignments, quizzes, calendar, forum, course contents). Cookie mode adds the Attendance plugin pages, which expose no web service. Credentials are stored only on this machine.' }),
    ),
  );

  /* --- Telegram ------------------------------------------------------ */
  const codeHost = el('div', { class: 'hint', text: '' });
  const telegramCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' },
      el('h2', { text: 'Telegram' }),
      el('span', { class: `pill ${telegram.configured ? 'open' : 'unavailable'}`, text: telegram.configured ? (telegram.polling ? 'polling' : 'token set') : 'token missing' }),
    ),
    el('div', { class: 'card-body', style: 'display:grid;gap:12px' },
      telegram.configured
        ? el('p', { class: 'hint', text: telegram.polling
          ? 'EzSpectrumEz is polling the existing bot token. Only one process may poll a bot token at a time.'
          : 'Send-only mode: commands are disabled, outgoing notifications still work.' })
        : el('div', { class: 'warnbox', text: 'Set TELEGRAM_BOT_TOKEN in .env (or the environment) to reuse the existing bot. Do not create a second bot.' }),
      el('div', null,
        el('b', { style: 'font-size:13px', text: 'Linked chats' }),
        telegram.chats && telegram.chats.length
          ? el('ul', { class: 'list', style: 'margin-top:6px;border:1px solid var(--line);border-radius:10px;overflow:hidden' }, telegram.chats.map((chat) => el('li', { class: 'item', style: 'grid-template-columns:1fr auto;padding:9px 12px' },
            el('div', null, el('div', { class: 'title', text: chat.display_name || chat.chat_id }), el('div', { class: 'meta', text: `${chat.username ? '@' + chat.username + ' · ' : ''}${chat.chat_id}` })),
            el('button', { class: 'btn ghost sm', type: 'button', text: 'Unlink', onclick: async () => {
              try { await api.del(`/api/telegram/chats/${chat.chat_id}`); toast('Chat unlinked'); await renderView(); }
              catch (error) { toast(error.message, 'error'); }
            } }),
          )))
          : el('p', { class: 'hint', text: 'No chat linked yet.' }),
      ),
      el('div', { class: 'inline-form' },
        el('button', { class: 'btn primary', type: 'button', text: 'Generate link code', onclick: async () => {
          try {
            const result = await api.post('/api/telegram/link-code');
            codeHost.replaceChildren(el('span', { text: 'Send ' }), el('code', { class: 'linkcode', text: `/start ${result.code}` }), el('span', { text: ' to your bot within 15 minutes.' }));
          } catch (error) { toast(error.message, 'error'); }
        } }),
        el('button', { class: 'btn', type: 'button', text: 'Send test message', onclick: async () => {
          try { const result = await api.post('/api/notifications/test'); toast(`Test sent to ${result.sent} chat(s)`, 'ok'); }
          catch (error) { toast(error.message, 'error'); }
        } }),
      ),
      codeHost,
    ),
  );

  /* --- notifications -------------------------------------------------- */
  const offsetChoices = [[10080, '7 days'], [4320, '3 days'], [1440, '24 hours'], [120, '2 hours']];
  const offsets = new Set(settings.settings.reminder_offsets || []);
  const offsetsHost = el('div', { class: 'chips' }, offsetChoices.map(([minutes, label]) => el('button', {
    class: `chip-toggle ${offsets.has(minutes) ? 'active' : ''}`,
    type: 'button',
    onclick: async (event) => {
      const next = new Set(settings.settings.reminder_offsets || []);
      if (next.has(minutes)) next.delete(minutes); else next.add(minutes);
      if (!next.size) { toast('Keep at least one reminder', 'error'); return; }
      try {
        const result = await api.patch('/api/settings', { reminder_offsets: [...next] });
        state.settings = result.settings;
        settings.settings = result.settings;
        renderView();
      } catch (error) { toast(error.message, 'error'); }
    },
  }, label)));

  const quietStart = el('input', { type: 'text', value: settings.settings.quiet_hours_start, style: 'width:82px', 'aria-label': 'Quiet hours start' });
  const quietEnd = el('input', { type: 'text', value: settings.settings.quiet_hours_end, style: 'width:82px', 'aria-label': 'Quiet hours end' });
  const digest = el('input', { type: 'text', value: settings.settings.digest_time, style: 'width:82px', 'aria-label': 'Digest time' });
  const saveText = async (key, input, label) => {
    try {
      const result = await api.patch('/api/settings', { [key]: input.value });
      state.settings = result.settings;
      settings.settings = result.settings;
      toast(`${label} saved`, 'ok');
    } catch (error) { toast(error.message, 'error'); }
  };

  const notifyCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' }, el('h2', { text: 'Notifications' })),
    el('div', { class: 'card-body' },
      toggleField('notifications_enabled', 'Master switch', 'Turn off to silence every channel without losing data.'),
      toggleField('notify.assignment', 'Assignment deadlines', '7 days, 3 days and 24 hours before a deadline by default.'),
      toggleField('notify.quiz', 'Quizzes', ''),
      toggleField('notify.exam', 'Tests and examinations', ''),
      toggleField('notify.announcement', 'Course announcements', 'Only when a new post is detected.'),
      toggleField('notify.material', 'New learning materials', ''),
      toggleField('notify.changes', 'Deadline changes', 'When Spectrum moves a date you already know about.'),
      toggleField('notify.new_events', 'Newly published activities', ''),
      toggleField('attendance_notify', 'Attendance alerts (off by default)', 'Only turn this on if you want a ping when a session opens.'),
      el('div', { class: 'field' },
        el('div', { class: 'copy' }, el('b', { text: 'Deadline reminders' }), el('span', { text: 'How early to warn you. Applies to assignments, quizzes, tests, exams and personal tasks.' })),
        el('div', { class: 'control' }, offsetsHost),
      ),
      el('div', { class: 'field' },
        el('div', { class: 'copy' }, el('b', { text: 'Delivery mode' }), el('span', { text: 'Immediate sends each notification. Digest groups them into one summary per day.' })),
        el('div', { class: 'control' },
          el('select', { 'aria-label': 'Delivery mode', onchange: async (event) => {
            try { const result = await api.patch('/api/settings', { delivery_mode: event.target.value }); state.settings = result.settings; settings.settings = result.settings; toast('Delivery mode saved', 'ok'); }
            catch (error) { toast(error.message, 'error'); }
          } },
            el('option', { value: 'immediate', text: 'Immediate', selected: settings.settings.delivery_mode === 'immediate' }),
            el('option', { value: 'digest', text: 'Daily digest', selected: settings.settings.delivery_mode === 'digest' }),
          ),
        ),
      ),
      el('div', { class: 'field' },
        el('div', { class: 'copy' }, el('b', { text: 'Quiet hours' }), el('span', { text: `No messages between these times (${tz()}).` })),
        el('div', { class: 'control' }, quietStart, el('span', { class: 'muted', text: '–' }), quietEnd,
          el('button', { class: 'btn sm', type: 'button', text: 'Save', onclick: async () => {
            try { const result = await api.patch('/api/settings', { quiet_hours_start: quietStart.value, quiet_hours_end: quietEnd.value }); settings.settings = result.settings; state.settings = result.settings; toast('Quiet hours saved', 'ok'); }
            catch (error) { toast(error.message, 'error'); }
          } }),
        ),
      ),
      el('div', { class: 'field' },
        el('div', { class: 'copy' }, el('b', { text: 'Digest time' }), el('span', { text: 'When the daily summary is delivered (digest mode only).' })),
        el('div', { class: 'control' }, digest, el('button', { class: 'btn sm', type: 'button', text: 'Save', onclick: () => saveText('digest_time', digest, 'Digest time') })),
      ),
    ),
  );

  /* --- attendance ----------------------------------------------------- */
  const intervalInput = el('input', { type: 'number', min: '2', max: '120', value: settings.settings.monitor_interval_minutes, style: 'width:82px', 'aria-label': 'Check every N minutes' });
  const attendanceCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' }, el('h2', { text: 'Attendance monitoring' })),
    el('div', { class: 'card-body' },
      toggleField('attendance_monitor', 'Background monitoring', 'Watch every enrolled course for newly opened sessions. Independent of notifications.'),
      toggleField('attendance_notify', 'Alert me when a session opens', 'Off by default. Monitoring still runs when this is off.'),
      toggleField('attendance_visibility', 'Show attendance status on the dashboard', ''),
      el('div', { class: 'field' },
        el('div', { class: 'copy' }, el('b', { text: 'Check frequency' }), el('span', { text: 'How often Spectrum is polled. Requests are spaced out to stay polite.' })),
        el('div', { class: 'control' }, intervalInput, el('span', { class: 'muted', text: 'min' }),
          el('button', { class: 'btn sm', type: 'button', text: 'Save', onclick: () => saveText('monitor_interval_minutes', intervalInput, 'Frequency') })),
      ),
      el('p', { class: 'hint', text: 'Attendance is never submitted automatically. Every submission needs your explicit confirmation and a genuinely open session.' }),
    ),
  );

  /* --- calendar ------------------------------------------------------- */
  const fileInput = el('input', { type: 'file', accept: '.ics,text/calendar', 'aria-label': 'Import calendar file', onchange: async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    const body = new FormData();
    body.append('file', file);
    try {
      const result = await api.request('POST', '/api/import/ics', body);
      toast(`Imported ${result.parsed} events (${result.created} new)`, 'ok');
      await renderView();
    } catch (error) { toast(error.message, 'error'); }
    event.target.value = '';
  } });
  const googleCard = el('section', { class: 'card' },
    el('div', { class: 'card-head' }, el('h2', { text: 'Calendar & Google' })),
    el('div', { class: 'card-body', style: 'display:grid;gap:12px' },
      el('div', { class: 'field' },
        el('div', { class: 'copy' }, el('b', { text: 'Import an .ics calendar' }), el('span', { text: 'Useful before Spectrum is connected. Imported events de-duplicate by UID.' })),
        el('div', { class: 'control' }, el('label', { class: 'btn sm' }, 'Choose file', fileInput)),
      ),
      el('div', { class: 'field' },
        el('div', { class: 'copy' }, el('b', { text: 'Export' }), el('span', { text: 'Download every tracked event as a standard calendar file.' })),
        el('div', { class: 'control' }, el('a', { class: 'btn sm', href: '/api/export.ics', text: 'Download .ics' })),
      ),
      el('div', { class: 'field' },
        el('div', { class: 'copy' },
          el('b', { text: 'Google Calendar' }),
          el('span', { text: google.configured
            ? (google.connected ? `Connected · ${google.synced_events} events mapped` : 'Configured on the server, not connected yet')
            : 'Optional. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to .env to enable. Everything else works without it.' })),
        el('div', { class: 'control' },
          google.configured && !google.connected ? el('button', { class: 'btn primary sm', type: 'button', text: 'Connect', onclick: async () => {
            try { const result = await api.get('/api/google/auth-url'); window.location.href = result.url; }
            catch (error) { toast(error.message, 'error'); }
          } }) : null,
          google.connected ? el('button', { class: 'btn sm', type: 'button', text: 'Sync now', onclick: async () => {
            try { const result = await api.post('/api/google/sync'); toast(`Google sync: +${result.created} ~${result.updated} -${result.deleted}`, 'ok'); await renderView(); }
            catch (error) { toast(error.message, 'error'); }
          } }) : null,
          google.connected ? el('button', { class: 'btn danger sm', type: 'button', text: 'Disconnect', onclick: async () => {
            try { await api.post('/api/google/disconnect'); toast('Google Calendar disconnected'); await renderView(); }
            catch (error) { toast(error.message, 'error'); }
          } }) : null,
        ),
      ),
    ),
  );

  host.replaceChildren(el('div', { class: 'settings' }, spectrumCard, telegramCard, notifyCard, attendanceCard, googleCard));
}

/* ------------------------------------------------------------------ boot */
document.addEventListener('DOMContentLoaded', boot);
