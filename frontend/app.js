'use strict';

/* ---------- утилиты ---------- */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const uid = () => Date.now().toString(36) + Math.random().toString(36).slice(2, 8);

function fmtNum(v, d = 4) {
  if (v == null || Number.isNaN(v)) return '';
  return Number(v).toLocaleString('ru-RU', { minimumFractionDigits: d, maximumFractionDigits: d });
}
function fmtDT(s) {
  if (!s) return '—';
  const m = String(s).match(/^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?/);
  if (!m) return esc(s);
  const d = `${m[3]}.${m[2]}.${m[1]}`;
  return m[4] && m[4] !== '00:00:00' && m[4] !== '00:00' ? `${d} ${m[4]}` : d;
}

const STATUS = {
  ok: 'успешно', warning: 'с предупреждением', error: 'ошибка', dry_run: 'тестовый режим', running: 'выполняется',
  new: 'новая', changed: 'изменилась', new_day: 'новый день', duplicate: 'уже отправлена',
  stale: 'кривая не строилась', no_tenor: 'нет срока в API', no_curve: 'нет кривой в API',
  no_field: 'нет поля', api_error: 'ошибка API',
};
const SEND = new Set(['new', 'changed', 'new_day']);
const MODE = { online: 'Онлайн', history: 'История' };
const TRIGGER = { schedule: 'по расписанию', manual: 'вручную' };
const SOURCE = { swaps: 'Процентные свопы', cds: 'CDS' };
const FIELD_FALLBACK = { swaps: ['model_mid_pct'], cds: ['par_spread_bp', 'qs_bp', 'puf_pct.100', 'puf_pct.500'] };
const badge = (status, title) => `<span class="badge ${esc(status)}">${esc(title ?? STATUS[status] ?? status)}</span>`;

function fieldTitle(f) {
  if (f === 'model_mid_pct') return 'Модельный мид, % годовых';
  if (f === 'par_spread_bp') return 'Par spread, б.п.';
  if (f === 'qs_bp') return 'Quoted spread (QS), б.п.';
  const m = /^puf_pct\.(\d+)$/.exec(f);
  return m ? `Upfront (PUF) при купоне ${m[1]} б.п., %` : f;
}

/* ---------- состояние ---------- */
const S = {
  tab: 'overview',
  rev: 0,
  savedJson: '',
  cfg: null,
  status: null,
  catalog: null,
  catalogLoading: false,
  selGroup: null,
  preview: null,          // { mode, data, onlySend }
  previewLoading: null,
  busy: {},
  log: { sub: 'runs', runs: [], sends: [], state: [], insid: '', mode: '', runId: null },
};

async function api(path, opts = {}) {
  const init = { method: opts.method || 'GET', headers: { 'Content-Type': 'application/json' } };
  if (opts.body !== undefined) init.body = JSON.stringify(opts.body);
  const res = await fetch(path, init);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    const d = data && data.detail;
    const msg = (d && d.errors && d.errors.join('; ')) || (typeof d === 'string' ? d : '') || `HTTP ${res.status}`;
    const err = new Error(msg);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function toast(msg, kind = '') {
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $('#toasts').appendChild(el);
  setTimeout(() => el.remove(), (kind === 'err' ? 9000 : 4500) + Math.min(String(msg).length * 40, 12000));
}

function showErrors(title, list) {
  const box = $('#errors');
  box.innerHTML = `<button class="btn small ghost close" data-act="close-errors">✕</button><b>${esc(title)}</b>
    <ul>${(list || []).map((e) => `<li>${esc(e)}</li>`).join('')}</ul>`;
  box.hidden = false;
  window.scrollTo({ top: 0, behavior: 'smooth' });
}
const hideErrors = () => { $('#errors').hidden = true; };

/* ---------- конфигурация ---------- */
const isDirty = () => S.cfg && JSON.stringify(S.cfg) !== S.savedJson;
function updateSavebar() { $('#savebar').hidden = !isDirty(); }

function setConfig(r) {
  S.rev = r.rev;
  S.cfg = r.config;
  S.savedJson = JSON.stringify(r.config);
  updateSavebar();
}

async function loadConfig() { setConfig(await api('/api/config')); }

async function save() {
  if (!isDirty()) return;
  try {
    const r = await api('/api/config', { method: 'PUT', body: { rev: S.rev, config: S.cfg } });
    setConfig(r);
    hideErrors();
    toast('Конфигурация сохранена', 'ok');
    (r.warnings || []).forEach((w) => toast(w));
    await refreshStatus();
    render();
  } catch (e) {
    if (e.status === 422) showErrors('Не сохранено — исправьте ошибки:', e.data.detail.errors);
    else if (e.status === 409) showErrors('Не сохранено:', [e.message, 'Обновите страницу, чтобы получить актуальную версию (ваши правки при этом пропадут).']);
    else toast(`Ошибка сохранения: ${e.message}`, 'err');
  }
}

function revert() {
  if (!confirm('Отменить все несохранённые изменения?')) return;
  S.cfg = JSON.parse(S.savedJson);
  hideErrors();
  updateSavebar();
  render();
}

/* ---------- данные с сервера ---------- */
async function refreshStatus() {
  try {
    S.status = await api('/api/status');
  } catch (e) {
    S.status = null;
    toast(`Сервер недоступен: ${e.message}`, 'err');
  }
  const pill = $('#modePill');
  if (S.status) {
    pill.className = `pill ${S.status.dry_run ? 'dry' : 'live'}`;
    pill.textContent = S.status.dry_run ? 'Тестовый режим' : 'Боевой режим';
  }
  renderAlerts();
  if (S.tab === 'overview') renderOverviewTop();
}

async function loadCatalog() {
  S.catalogLoading = true;
  if (S.tab === 'overview') renderOverviewTop();
  try {
    S.catalog = await api('/api/catalog');
  } catch (e) {
    S.catalog = { swaps: [], cds: [], errors: { swaps: e.message, cds: e.message }, fields: FIELD_FALLBACK };
  }
  S.catalogLoading = false;
  if (S.tab === 'overview') renderOverviewTop();
  if (S.tab === 'mapping') refreshDerived(true);
}

function findCurve(source, code) {
  if (!S.catalog || !code) return null;
  const list = S.catalog[source] || [];
  return list.find((c) => c.code === code) || list.find((c) => c.code.toUpperCase() === code.toUpperCase()) || null;
}

/* ---------- вкладки ---------- */
function setTab(tab) {
  S.tab = tab;
  $$('#tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  $$('.tab').forEach((s) => { s.hidden = s.id !== `tab-${tab}`; });
  render();
  if (tab === 'log') loadLog();
}

function render() {
  if (!S.cfg) return;
  if (S.tab === 'overview') renderOverview();
  else if (S.tab === 'mapping') renderMapping();
  else if (S.tab === 'settings') renderSettings();
  else if (S.tab === 'log') renderLog();
}

/* =====================================================================
   ОБЗОР
   ===================================================================== */
function renderOverview() {
  const el = $('#tab-overview');
  if (!$('#ovTop', el)) el.innerHTML = '<div id="ovTop"></div><div id="ovPreview"></div>';
  renderOverviewTop();
  renderPreview();
}

function renderOverviewTop() {
  const el = $('#ovTop');
  if (!el) return;
  const st = S.status;
  if (!st) { el.innerHTML = '<div class="empty"><span class="spin"></span> Загрузка…</div>'; return; }
  const banner = st.dry_run
    ? `<div class="banner dry"><b>Тестовый режим.</b> Цены рассчитываются и видны в предпросмотре, но в SFA не записываются. Выключается в «Настройках».</div>`
    : `<div class="banner live"><b>Боевой режим.</b> Новые цены записываются в <code>${esc(st.sfa.table)}</code>.</div>`;
  const warns = st.warnings.length ? `<ul class="warnings">${st.warnings.map((w) => `<li>${esc(w)}</li>`).join('')}</ul>` : '';
  const dirty = isDirty() ? '<div class="banner warn">Есть несохранённые изменения конфигурации. Запуски и предпросмотр используют сохранённую версию.</div>' : '';
  el.innerHTML = `${banner}${dirty}${warns}
    <div class="grid cols-3">
      ${modeCard('online')}
      ${modeCard('history')}
      ${connCard()}
    </div>`;
}

function modeCard(mode) {
  const st = S.status;
  const m = st[mode];
  const last = m.last;
  const sched = mode === 'online'
    ? `каждые ${m.interval_sec} с`
    : `ежедневно в ${esc(m.time)}, за ${m.days} дн.`;
  const busy = S.busy[mode] || m.running;
  const lastHtml = last
    ? `${fmtDT(last.started_at)} ${badge(last.status)}${last.trigger ? ` <span class="muted small">${esc(TRIGGER[last.trigger] || last.trigger)}</span>` : ''}`
    : '—';
  return `<div class="panel">
    <h2>${mode === 'online' ? 'Онлайн-цены' : 'Исторические цены'}</h2>
    <dl class="kv">
      <dt>Статус</dt><dd>${m.enabled ? 'включено' : '<span class="missing">выключено</span>'}</dd>
      <dt>Расписание</dt><dd>${sched}</dd>
      <dt>Рынок</dt><dd>${m.market ? `<code>${esc(m.market)}</code>` : '<span class="missing">не указан</span>'}</dd>
      <dt>Последний запуск</dt><dd>${lastHtml}</dd>
      ${last ? `<dt>Результат</dt><dd class="small">${esc(last.message || '')}</dd>` : ''}
      ${mode === 'history' ? `<dt>Последняя успешная</dt><dd>${fmtDT(m.last_success_date)}</dd>` : ''}
      <dt>Следующий</dt><dd>${m.enabled && m.next_run_at ? fmtDT(m.next_run_at) : '—'}</dd>
    </dl>
    <div class="card-actions">
      <button class="btn" data-act="preview" data-mode="${mode}" ${S.previewLoading === mode ? 'disabled' : ''}>
        ${S.previewLoading === mode ? '<span class="spin"></span> ' : ''}Предпросмотр</button>
      <button class="btn ${st.dry_run ? '' : 'primary'}" data-act="run" data-mode="${mode}" ${busy ? 'disabled' : ''}>
        ${busy ? '<span class="spin"></span> ' : ''}${st.dry_run ? 'Прогнать сейчас' : 'Отправить сейчас'}</button>
    </div>
  </div>`;
}

function connCard() {
  const st = S.status;
  const s = S.cfg.settings;
  const cat = S.catalog;
  const apiState = (src) => {
    if (S.catalogLoading) return '<span class="spin"></span>';
    if (!cat) return '—';
    if (cat.errors && cat.errors[src]) return `${badge('error', 'недоступен')} <div class="small missing">${esc(cat.errors[src])}</div>`;
    const n = (cat[src] || []).length;
    return badge('ok', `${n} ${src === 'swaps' ? 'кривых' : 'контр. лиц'}`);
  };
  return `<div class="panel">
    <h2>Подключения</h2>
    <dl class="kv">
      <dt>API свопов</dt><dd>${apiState('swaps')}<div class="small muted mono">${esc(s.curves_api_url)}</div></dd>
      <dt>API CDS</dt><dd>${apiState('cds')}<div class="small muted mono">${esc(s.credit_api_url)}</div></dd>
      <dt>SFA</dt><dd>${st.sfa.configured ? `<span class="mono small">${esc(st.sfa.conn)}</span>` : '<span class="missing">не задано (SFA_CONN_STR)</span>'}
        ${st.sfa.legacy_tls ? '<div class="small muted">разрешены TLS 1.0/1.1 (SFA_LEGACY_TLS)</div>' : ''}</dd>
      ${st.kerberos ? `<dt>Kerberos</dt><dd>${krbBadge(st.kerberos)} <span class="mono small">${esc(st.kerberos.principal || 'учётка не задана')}</span>
        ${st.kerberos.needs_password ? `<div class="small missing">${esc(st.kerberos.problem_text)}</div>`
          : st.kerberos.last_error ? `<div class="small missing">${esc(st.kerberos.last_error)}</div>` : ''}</dd>` : ''}
      <dt>Маппинг</dt><dd>${st.groups} групп, ${st.instruments} инструментов</dd>
    </dl>
    <div class="card-actions">
      <button class="btn" data-act="reload-catalog">Проверить API</button>
      <button class="btn" data-act="test-sfa" ${st.sfa.configured ? '' : 'disabled'}>Проверить SFA</button>
      ${st.kerberos ? (st.kerberos.needs_password ? '<button class="btn primary" data-act="goto-krb">Ввести пароль</button>'
        : '<button class="btn" data-act="kinit">Обновить билет</button>') : ''}
    </div>
  </div>`;
}

async function doPreview(mode) {
  S.previewLoading = mode;
  renderOverviewTop();
  try {
    const data = await api(`/api/preview/${mode}`);
    S.preview = { mode, data, onlySend: S.preview?.mode === mode ? S.preview.onlySend : false };
  } catch (e) {
    toast(`Предпросмотр не удался: ${e.message}`, 'err');
  }
  S.previewLoading = null;
  renderOverviewTop();
  renderPreview();
  $('#ovPreview')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function renderPreview() {
  const el = $('#ovPreview');
  if (!el) return;
  const p = S.preview;
  if (!p) { el.innerHTML = ''; return; }
  const d = p.data;
  const rows = d.candidates.filter((c) => !p.onlySend || c.send);
  const counts = Object.entries(d.counts).sort((a, b) => b[1] - a[1])
    .map(([k, v]) => badge(k, `${STATUS[k] || k}: ${v}`)).join(' ');
  const errs = Object.entries(d.api_errors || {}).map(([k, v]) => `<li>${esc(k)}: ${esc(v)}</li>`).join('');
  const dec = (c) => (c.decimals ?? 4);
  el.innerHTML = `<div class="panel" style="margin-top:16px">
    <div class="row" style="margin-bottom:10px">
      <h2 class="grow" style="margin:0">Предпросмотр: ${p.mode === 'online' ? 'онлайн-цены' : `история ${d.dates ? `${fmtDT(d.dates[0])} – ${fmtDT(d.dates[d.dates.length - 1])}` : ''}`}
        <span class="muted small">· рынок ${d.market ? `<code>${esc(d.market)}</code>` : '<span class="missing">не указан</span>'} · на ${fmtDT(d.now)}</span></h2>
      <label class="check small"><input type="checkbox" data-act="only-send" ${p.onlySend ? 'checked' : ''}> только к отправке</label>
      <button class="btn small" data-act="preview" data-mode="${p.mode}">Обновить</button>
      <button class="btn small ghost" data-act="close-preview">✕</button>
    </div>
    <div class="row" style="margin-bottom:10px">
      <b>К отправке: ${d.to_send}</b>
      <span class="counts">${counts}</span>
    </div>
    ${errs ? `<ul class="warnings"><li>Ошибки API:<ul>${errs}</ul></li></ul>` : ''}
    ${d.candidates.length === 0 ? '<div class="empty">Нет активных строк маппинга — заведите группы на вкладке «Маппинг».</div>' : `
    <div class="table-wrap" style="max-height:60vh">
      <table>
        <thead><tr>
          <th>Инструмент SFA</th><th>Группа</th><th>Срок</th><th>day</th>
          <th class="num">Цена</th><th class="num">Была</th><th>Кривая от</th><th>Статус</th><th>Примечание</th>
        </tr></thead>
        <tbody>${rows.map((c) => `<tr class="${c.send ? '' : 'off'}">
          <td class="mono">${esc(c.insid)}</td>
          <td>${esc(c.group_name)}</td>
          <td class="mono">${esc(c.tenor)}</td>
          <td class="nowrap">${fmtDT(c.day)}</td>
          <td class="num">${fmtNum(c.price, dec(c))}</td>
          <td class="num muted">${c.prev_price != null ? fmtNum(c.prev_price, dec(c)) : ''}</td>
          <td class="nowrap">${fmtDT(c.as_of_date)}</td>
          <td>${badge(c.status)}${c.excluded ? ' <span class="badge warning" title="Узел исключён из бутстрепа CDS-кривой">excl</span>' : ''}</td>
          <td class="small muted">${esc(c.note || '')}</td>
        </tr>`).join('')}</tbody>
      </table>
    </div>`}
  </div>`;
}

async function runNow(mode) {
  const live = !S.status.dry_run;
  const what = mode === 'online' ? 'онлайн-цены' : `исторические цены за ${S.status.history.days} дн.`;
  if (live && !confirm(`Отправить в SFA новые ${what}?\nУже отправленные значения повторно не уйдут.`)) return;
  if (isDirty()) toast('Запуск идёт по сохранённой конфигурации — несохранённые правки не учитываются');
  S.busy[mode] = true;
  renderOverviewTop();
  try {
    const r = await api(`/api/run/${mode}`, { method: 'POST' });
    toast(`${MODE[mode]}: ${r.message}`, r.status === 'error' ? 'err' : 'ok');
  } catch (e) {
    toast(`Ошибка запуска: ${e.message}`, 'err');
  }
  S.busy[mode] = false;
  await refreshStatus();
  if (S.preview && S.preview.mode === mode) doPreview(mode);
}

const krbBadge = (k) => (k.ticket ? badge('ok', 'билет есть') : badge('error', 'нет билета'));
const PW_BADGE = { ok: ['ok', 'в порядке'], soon: ['warning', 'скоро менять'], due: ['error', 'пора менять'] };

function pwText(p) {
  if (!p || p.level === 'off') return 'напоминание о смене пароля выключено';
  if (p.level === 'unknown') return 'дата смены пароля неизвестна — введите пароль здесь, и напоминание заработает';
  const left = p.days_left;
  const when = left > 0 ? `осталось ${left} дн.` : left === 0 ? 'срок сегодня' : `срок прошёл ${-left} дн. назад`;
  return `сменён ${fmtDT(p.changed_on)} (${p.age_days} дн. назад), плановая смена до ${fmtDT(p.due_on)}: ${when}`;
}

/** Плашка под шапкой на всех вкладках: пароль сменился, нет билета, пора менять пароль. */
function renderAlerts() {
  const el = $('#alerts');
  const k = S.status && S.status.kerberos;
  let html = '';
  if (k) {
    const btn = '<button class="btn small" data-act="goto-krb">Ввести пароль</button>';
    const p = k.password || {};
    if (k.needs_password) {
      html = `<div class="alert err"><span><b>Доменная учётка.</b> ${esc(k.problem_text)}
        ${k.ticket ? 'Текущий билет ещё действует — отправка в SFA пока идёт.' : 'Без билета отправка в SFA не работает.'}</span>${btn}</div>`;
    } else if (!k.ticket) {
      html = `<div class="alert err"><span><b>Kerberos:</b> нет действующего билета${k.last_error ? ` — ${esc(k.last_error)}` : ''}.
        Повтор раз в минуту.</span><button class="btn small" data-act="kinit">Повторить сейчас</button></div>`;
    } else if (p.level === 'due') {
      html = `<div class="alert err"><span><b>Пароль доменной учётки:</b> плановый срок смены прошёл (${fmtDT(p.due_on)}).
        Смените пароль в домене и введите новый здесь — иначе отправка остановится, когда старый перестанет действовать.</span>${btn}</div>`;
    } else if (p.level === 'soon') {
      html = `<div class="alert warn"><span><b>Пароль доменной учётки:</b> плановая смена через ${p.days_left} дн. (до ${fmtDT(p.due_on)}).
        После смены введите новый пароль здесь.</span>${btn}</div>`;
    }
  }
  el.innerHTML = html;
  el.hidden = !html;
}

async function kinit() {
  try {
    const r = await api('/api/kerberos/kinit', { method: 'POST' });
    toast(r.ok ? 'Kerberos: билет получен' : `Kerberos: ${r.message || 'вход не выполнен'}`, r.ok ? 'ok' : 'err');
  } catch (e) {
    toast(e.message, 'err');
  }
  await refreshStatus();
  if (S.tab === 'settings') renderSettings();
}

async function saveKrb() {
  const pwd = $('#krbPassword');
  const msg = $('#krbMsg');
  const btn = $('#krbSubmit');
  if (!pwd.value) { msg.className = 'small missing'; msg.textContent = 'Введите пароль'; pwd.focus(); return; }
  btn.disabled = true;
  msg.className = 'small muted';
  msg.innerHTML = '<span class="spin"></span> Проверяю вход в домен…';
  let r;
  try {
    r = await api('/api/kerberos/credentials', {
      method: 'POST',
      body: { principal: $('#krbPrincipal').value.trim(), password: pwd.value, changed_on: $('#krbChanged').value || null },
    });
  } catch (e) {
    r = { ok: false, message: e.message };
  }
  pwd.value = '';
  if (r.ok) {
    toast(r.message, 'ok');
    await refreshStatus();
    renderSettings();
    return;
  }
  btn.disabled = false;
  msg.className = 'small missing';
  msg.textContent = r.message;
  pwd.focus();
}

function gotoKrb() {
  setTab('settings');
  setTimeout(() => {
    $('#krbPanel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    $('#krbPassword')?.focus({ preventScroll: true });
  }, 50);
}

async function sfaDiag() {
  if (S.tab !== 'settings') setTab('settings');
  const pre = $('#sfaDiag');
  pre.hidden = false;
  pre.textContent = 'Проверяю…';
  pre.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  try {
    const r = await api('/api/sfa/diag', { method: 'POST' });
    pre.textContent = r.lines.join('\n');
  } catch (e) {
    pre.textContent = `Ошибка: ${e.message}`;
  }
}

async function testSfa() {
  toast('Проверяю подключение к SFA…');
  try {
    const r = await api('/api/sfa/test', { method: 'POST' });
    toast(r.message, r.ok ? 'ok' : 'err');
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* =====================================================================
   МАППИНГ
   ===================================================================== */
const curGroup = () => S.cfg.groups.find((g) => g.id === S.selGroup) || null;

function renderMapping() {
  const el = $('#tab-mapping');
  if (!S.cfg.groups.find((g) => g.id === S.selGroup)) S.selGroup = S.cfg.groups[0]?.id ?? null;
  el.innerHTML = `<div class="mapping">
    <div class="panel glist"><div class="head"><h3 style="margin:0">Группы инструментов</h3>
      <button class="btn small primary" data-act="new-group">+ Новая</button></div>
      <div id="glist">${groupListInner()}</div>
    </div>
    <div class="panel" id="geditor">${groupEditor()}</div>
  </div>`;
}

function groupListInner() {
  if (!S.cfg.groups.length) return '<div class="hint" style="padding:6px">Пока пусто</div>';
  return S.cfg.groups.map((g) => {
    const active = g.rows.filter((r) => r.enabled).length;
    return `<div class="gitem ${g.id === S.selGroup ? 'sel' : ''} ${g.enabled ? '' : 'off'}" data-act="sel-group" data-id="${esc(g.id)}">
      <div class="t">${esc(g.name || '(без названия)')} ${badge(g.source, g.source === 'swaps' ? 'IRS' : 'CDS')}</div>
      <div class="s"><span class="mono">${esc(g.code || '—')}</span> · ${active}${active !== g.rows.length ? ` из ${g.rows.length}` : ''} инстр.${g.enabled ? '' : ' · выключена'}</div>
    </div>`;
  }).join('');
}

function baseTenors(g) { return g.source === 'swaps' ? S.cfg.settings.tenors_irs : S.cfg.settings.tenors_cds; }

function groupEditor() {
  const g = curGroup();
  if (!g) {
    return `<div class="empty">
      <p>Групп пока нет.</p>
      <p class="hint">Группа — набор инструментов одной кривой: например, «OIS RUONIA» (кривая <code>RUB-RUONIA-OIS</code>, корень <code>RUB OIS RUONIA</code>)
      или «CDS Газпром» (контрольное лицо <code>GAZP</code>, корень <code>RUB CDS GAZPROM</code>).<br>
      Система подставит к корню базовые сроки, дальше список можно поправить.</p>
      <button class="btn primary" data-act="new-group">+ Новая группа</button></div>`;
  }
  const fields = [...new Set([...(S.catalog?.fields?.[g.source] || FIELD_FALLBACK[g.source]), g.field])];
  const codes = (S.catalog?.[g.source] || []);
  const base = baseTenors(g);
  return `
    <div class="row" style="margin-bottom:12px">
      <h2 class="grow" style="margin:0" id="gTitle">${esc(g.name || '(без названия)')}</h2>
      <label class="check"><input type="checkbox" data-g="enabled" ${g.enabled ? 'checked' : ''}> группа активна</label>
      <button class="btn danger" data-act="del-group">Удалить группу</button>
    </div>
    <div class="gform">
      <label class="field"><span>Название группы</span><input type="text" data-g="name" value="${esc(g.name)}" placeholder="например, OIS RUONIA"></label>
      <label class="field"><span>Тип инструментов</span><select data-g="source">
        ${Object.entries(SOURCE).map(([k, v]) => `<option value="${k}" ${g.source === k ? 'selected' : ''}>${v}</option>`).join('')}
      </select></label>
      <label class="field"><span>${g.source === 'swaps' ? 'Код кривой в API' : 'Код контрольного лица в API'}</span>
        <input type="text" data-g="code" value="${esc(g.code)}" list="dl-codes" placeholder="${g.source === 'swaps' ? 'RUB-RUONIA-OIS' : 'GAZP'}" autocomplete="off">
        <datalist id="dl-codes">${codes.map((c) => `<option value="${esc(c.code)}">${esc(c.name)}</option>`).join('')}</datalist></label>
      <label class="field"><span>Корень имени в SFA</span><input type="text" data-g="root" value="${esc(g.root)}" placeholder="${g.source === 'swaps' ? 'RUB OIS RUONIA' : 'RUB CDS GAZPROM'}" class="mono"></label>
      <label class="field wide"><span>Что отправлять как цену</span><select data-g="field">
        ${fields.map((f) => `<option value="${esc(f)}" ${g.field === f ? 'selected' : ''}>${esc(fieldTitle(f))}</option>`).join('')}
      </select></label>
      <label class="field"><span>Валюта (curr)</span><input type="text" data-g="curr" value="${esc(g.curr)}"></label>
      <label class="field"><span>Знаков после запятой</span><input type="number" min="0" max="10" data-g="decimals" value="${g.decimals}"></label>
    </div>
    <div id="curveInfo" class="hint">${curveInfo(g)}</div>
    <div class="toolbar">
      <button class="btn" data-act="gen-base" title="${esc(base.join(' '))}">Сформировать из базовых сроков (${base.length})</button>
      <button class="btn" data-act="gen-api" id="btnGenApi">${genApiLabel(g)}</button>
      <button class="btn" data-act="apply-root" title="Имя = корень + пробел + срок">Применить корень к именам</button>
      <span class="grow"></span>
      <button class="btn" data-act="add-row">+ Строка</button>
    </div>
    ${g.rows.length ? `<div class="table-wrap"><table class="rows-table">
      <thead><tr><th style="width:40px">Вкл</th><th>Срок в API</th><th>Инструмент в SFA (insid)</th><th class="num">Цена сейчас</th><th style="width:40px"></th></tr></thead>
      <tbody>${g.rows.map((r, i) => rowHtml(g, r, i)).join('')}</tbody>
    </table></div>` : `<div class="empty">Строк нет. Укажите корень имени и нажмите «Сформировать из базовых сроков».</div>`}
    <div id="unmapped" style="margin-top:10px">${unmappedHtml(g)}</div>
    <p class="hint">Срок в API — как его публикует источник (1W, 1M, 1Y…). Если в SFA срок называется иначе, поправьте имя инструмента.
      При изменении срока имя обновляется само, если оно было собрано из корня. Изменения применяются после «Сохранить».</p>`;
}

function rowHtml(g, r, i) {
  return `<tr class="${r.enabled ? '' : 'off'}" data-row="${i}">
    <td><input type="checkbox" data-r="${i}" data-k="enabled" ${r.enabled ? 'checked' : ''}></td>
    <td class="tenor"><input type="text" data-r="${i}" data-k="tenor" value="${esc(r.tenor)}" style="text-transform:uppercase"></td>
    <td class="insid"><input type="text" data-r="${i}" data-k="insid" value="${esc(r.insid)}"></td>
    <td class="num nowrap" id="price-${i}">${priceCell(g, r)}</td>
    <td><button class="btn icon ghost danger" data-act="del-row" data-i="${i}" title="Удалить строку">✕</button></td>
  </tr>`;
}

function curveInfo(g) {
  if (!g.code) return 'Укажите код — подсказки берутся из API.';
  if (!S.catalog) return S.catalogLoading ? '<span class="spin"></span> Загружаю данные API…' : '';
  if (S.catalog.errors?.[g.source]) return `<span class="missing">API недоступен: ${esc(S.catalog.errors[g.source])}</span>`;
  const c = findCurve(g.source, g.code);
  if (!c) return `<span class="missing">«${esc(g.code)}» сейчас нет в API. Проверьте код или адрес API в настройках.</span>`;
  return `В API: <b>${esc(c.name)}</b> · кривая от ${fmtDT(c.as_of_date)} · сроки: <span class="mono">${esc(c.tenors.join(' '))}</span>`;
}

function genApiLabel(g) {
  const c = findCurve(g.source, g.code);
  return `Взять сроки из API${c ? ` (${c.tenors.length})` : ''}`;
}

function priceCell(g, r) {
  if (!S.catalog) return '<span class="muted">…</span>';
  if (S.catalog.errors?.[g.source]) return '<span class="missing">API недоступен</span>';
  const c = findCurve(g.source, g.code);
  if (!c) return '<span class="missing">нет кривой</span>';
  const q = c.quotes[r.tenor];
  if (!q) return '<span class="missing">нет срока в API</span>';
  const v = q.values[g.field];
  if (v == null) return '<span class="missing">нет поля</span>';
  return fmtNum(v, g.decimals) + (q.excluded ? ' <span class="badge warning" title="Узел исключён из бутстрепа CDS-кривой">excl</span>' : '');
}

function unmappedHtml(g) {
  const c = findCurve(g.source, g.code);
  if (!c) return '';
  const have = new Set(g.rows.map((r) => r.tenor));
  const miss = c.tenors.filter((t) => !have.has(t));
  if (!miss.length) return '';
  return `<div class="chips"><span class="hint">Есть в API, но нет в маппинге:</span>
    ${miss.map((t) => `<button class="chip" data-act="add-tenor" data-t="${esc(t)}" title="Добавить строку">+ ${esc(t)}</button>`).join('')}</div>`;
}

/** Обновляет всё, что зависит от данных API, не трогая поля ввода (чтобы не сбить фокус). */
function refreshDerived(updateList = false) {
  if (S.tab !== 'mapping') return;
  const g = curGroup();
  $('#glist') && ($('#glist').innerHTML = groupListInner());
  if (!g || !$('#geditor')) return;
  if ($('#curveInfo')) $('#curveInfo').innerHTML = curveInfo(g);
  if ($('#unmapped')) $('#unmapped').innerHTML = unmappedHtml(g);
  if ($('#btnGenApi')) $('#btnGenApi').textContent = genApiLabel(g);
  const dl = $('#dl-codes');
  if (dl && updateList) dl.innerHTML = (S.catalog?.[g.source] || []).map((c) => `<option value="${esc(c.code)}">${esc(c.name)}</option>`).join('');
  const fs = $('[data-g="field"]');
  if (fs && updateList) {
    const fields = [...new Set([...(S.catalog?.fields?.[g.source] || FIELD_FALLBACK[g.source]), g.field])];
    fs.innerHTML = fields.map((f) => `<option value="${esc(f)}" ${g.field === f ? 'selected' : ''}>${esc(fieldTitle(f))}</option>`).join('');
  }
  g.rows.forEach((r, i) => { const td = $(`#price-${i}`); if (td) td.innerHTML = priceCell(g, r); });
}

function renderEditor(focusSel) {
  $('#geditor').innerHTML = groupEditor();
  $('#glist').innerHTML = groupListInner();
  if (focusSel) $(focusSel)?.focus();
}

function genRows(g, tenors) {
  const root = g.root.trim();
  if (!root) { toast('Сначала укажите корень имени в SFA', 'err'); $('[data-g="root"]')?.focus(); return; }
  if (!tenors.length) { toast('Список сроков пуст', 'err'); return; }
  if (g.rows.length && !confirm(`Заменить текущие ${g.rows.length} строк на ${tenors.length} новых?`)) return;
  g.rows = tenors.map((t) => ({ tenor: t, insid: `${root} ${t}`, enabled: true }));
  renderEditor();
  updateSavebar();
}

function mappingClick(e) {
  const t = e.target.closest('[data-act]');
  if (!t) return;
  const act = t.dataset.act;
  const g = curGroup();
  if (act === 'new-group') {
    const ng = { id: uid(), name: '', source: 'swaps', code: '', root: '', field: 'model_mid_pct', curr: 'RUB', decimals: 4, enabled: true, rows: [] };
    S.cfg.groups.push(ng);
    S.selGroup = ng.id;
    renderMapping();
    $('[data-g="name"]')?.focus();
  } else if (act === 'sel-group') {
    S.selGroup = t.dataset.id;
    renderEditor();
  } else if (act === 'del-group' && g) {
    if (!confirm(`Удалить группу «${g.name || g.code}» с ${g.rows.length} строками?`)) return;
    S.cfg.groups = S.cfg.groups.filter((x) => x.id !== g.id);
    S.selGroup = null;
    renderMapping();
  } else if (act === 'gen-base' && g) {
    genRows(g, baseTenors(g));
    return;
  } else if (act === 'gen-api' && g) {
    const c = findCurve(g.source, g.code);
    if (!c) { toast('Кривая не найдена в API — проверьте код', 'err'); return; }
    genRows(g, c.tenors);
    return;
  } else if (act === 'apply-root' && g) {
    const root = g.root.trim();
    if (!root) { toast('Корень имени пуст', 'err'); return; }
    const changed = g.rows.filter((r) => r.insid !== `${root} ${r.tenor}`).length;
    if (!changed) { toast('Все имена уже собраны из корня'); return; }
    if (!confirm(`Пересобрать имена ${changed} строк как «${root} <срок>»?`)) return;
    g.rows.forEach((r) => { r.insid = `${root} ${r.tenor}`; });
    renderEditor();
  } else if (act === 'add-row' && g) {
    g.rows.push({ tenor: '', insid: g.root ? `${g.root.trim()} ` : '', enabled: true });
    renderEditor(`[data-r="${g.rows.length - 1}"][data-k="tenor"]`);
  } else if (act === 'add-tenor' && g) {
    const tn = t.dataset.t;
    g.rows.push({ tenor: tn, insid: g.root ? `${g.root.trim()} ${tn}` : tn, enabled: true });
    renderEditor();
  } else if (act === 'del-row' && g) {
    g.rows.splice(Number(t.dataset.i), 1);
    renderEditor();
  } else {
    return;
  }
  updateSavebar();
}

function mappingInput(e) {
  const el = e.target;
  const g = curGroup();
  if (!g) return;
  if (el.dataset.g) {
    const k = el.dataset.g;
    if (k === 'enabled') g.enabled = el.checked;
    else if (k === 'decimals') { const n = parseInt(el.value, 10); if (!Number.isNaN(n)) g.decimals = n; }
    else g[k] = el.value;
    if (k === 'name') { $('#gTitle').textContent = g.name || '(без названия)'; }
    if (k === 'source' && e.type === 'change') {
      g.field = g.source === 'swaps' ? 'model_mid_pct' : 'par_spread_bp';
      renderEditor();
    } else if (k === 'code' && e.type === 'change') {
      const c = findCurve(g.source, g.code);
      if (c && !g.name.trim()) { g.name = c.name; const n = $('[data-g="name"]'); if (n) n.value = g.name; $('#gTitle').textContent = g.name; }
      refreshDerived();
    } else if (['field', 'decimals', 'code'].includes(k)) {
      refreshDerived();
    } else {
      $('#glist').innerHTML = groupListInner();
    }
  } else if (el.dataset.r !== undefined) {
    const i = Number(el.dataset.r);
    const r = g.rows[i];
    if (!r) return;
    const k = el.dataset.k;
    if (k === 'enabled') {
      r.enabled = el.checked;
      el.closest('tr').classList.toggle('off', !r.enabled);
      $('#glist').innerHTML = groupListInner();
    } else if (k === 'tenor') {
      const nt = el.value.trim().toUpperCase();
      const root = g.root.trim();
      const auto = !r.insid.trim() || r.insid === root || r.insid === `${root} ${r.tenor}` || r.insid === `${root} `;
      r.tenor = nt;
      if (auto && root) {
        r.insid = `${root} ${nt}`;
        const inp = $(`[data-r="${i}"][data-k="insid"]`);
        if (inp) inp.value = r.insid;
      }
      $(`#price-${i}`).innerHTML = priceCell(g, r);
      if ($('#unmapped')) $('#unmapped').innerHTML = unmappedHtml(g);
    } else if (k === 'insid') {
      r.insid = el.value;
    }
  }
  updateSavebar();
}

/* =====================================================================
   НАСТРОЙКИ
   ===================================================================== */
const SETTINGS_FORM = [
  { section: 'Режим работы' },
  { k: 'dry_run', t: 'bool', label: 'Тестовый режим', desc: 'Пока включено, цены только рассчитываются и видны в предпросмотре: в SFA ничего не пишется, память отправок не меняется.' },
  { k: 'sfa_table', label: 'Таблица для цен', desc: 'Куда вставляются строки (day, price, insid, market, curr). Воркер Front Arena переносит их в цены SFA.' },
  { section: 'Источники цен' },
  { k: 'curves_api_url', label: 'API процентных свопов', desc: 'Базовый адрес, например http://ИМЯ-КОМПЬЮТЕРА:8090/api/curves/public. Из Docker-контейнера localhost — это сам контейнер: используйте имя компьютера или host.docker.internal.' },
  { k: 'credit_api_url', label: 'API CDS', desc: 'Например http://ИМЯ-КОМПЬЮТЕРА:8090/api/credit/public' },
  { k: 'timezone', label: 'Часовой пояс', desc: 'Для значения day и расписания истории, например Europe/Moscow' },
  { section: 'Онлайн-цены' },
  { k: 'online_enabled', t: 'bool', label: 'Отправлять онлайн-цены' },
  { k: 'online_interval_sec', t: 'int', label: 'Интервал опроса, секунд', min: 10, max: 3600 },
  { k: 'online_market', label: 'Рынок (market)', desc: 'Для онлайн-цен, как в текущем скрипте: OTC' },
  { k: 'online_resend_daily', t: 'bool', label: 'Раз в день обновлять дату', desc: 'Первая отправка за день уходит с новой датой, даже если цена не менялась. Внутри дня одинаковые цены не дублируются.' },
  { section: 'Исторические цены' },
  { k: 'history_enabled', t: 'bool', label: 'Ежедневная сверка истории' },
  { k: 'history_time', t: 'time', label: 'Время запуска' },
  { k: 'history_days', t: 'int', label: 'Глубина, дней', min: 1, max: 60, desc: 'Включая сегодня: 7 — сегодня и шесть предыдущих дней. Цена уходит с датой кривой (as_of_date), в 00:00.' },
  { k: 'history_market', label: 'Рынок (market)', desc: 'Отдельный рынок для исторических цен' },
  { k: 'history_send_stale', t: 'bool', label: 'Заполнять дни без кривой', desc: 'Если за дату кривая не строилась (выходной, праздник), отправить на эту дату последнюю более раннюю цену. По умолчанию такие дни пропускаются.' },
  { section: 'Пароль доменной учётки (Kerberos)', krbOnly: true },
  { k: 'kerberos_password_days', t: 'int', krbOnly: true, label: 'Срок действия пароля, дней', min: 0, max: 3650, desc: 'Как часто домен требует менять пароль. От даты смены считается напоминание; 0 — не напоминать.' },
  { k: 'kerberos_warn_days', t: 'int', krbOnly: true, label: 'Предупреждать за, дней', min: 0, max: 90, desc: 'За сколько дней до плановой смены показывать жёлтую плашку.' },
  { section: 'Базовые наборы сроков' },
  { k: 'tenors_irs', t: 'tenors', label: 'Процентные свопы', desc: 'Через пробел. Используется кнопкой «Сформировать из базовых сроков».' },
  { k: 'tenors_cds', t: 'tenors', label: 'CDS' },
];

function settingInput(f, v) {
  const attrs = `data-s="${f.k}" data-t="${f.t || 'str'}" id="s-${f.k}"`;
  if (f.t === 'bool') return `<label class="check"><input type="checkbox" ${attrs} ${v ? 'checked' : ''}> ${v ? 'включено' : 'выключено'}</label>`;
  if (f.t === 'int') return `<input type="number" ${attrs} value="${esc(v)}" min="${f.min ?? ''}" max="${f.max ?? ''}" style="width:120px">`;
  if (f.t === 'time') return `<input type="time" ${attrs} value="${esc(v)}" style="width:120px">`;
  if (f.t === 'tenors') return `<input type="text" ${attrs} value="${esc((v || []).join(' '))}" class="mono">`;
  return `<input type="text" ${attrs} value="${esc(v)}">`;
}

function renderSettings() {
  const s = S.cfg.settings;
  const st = S.status;
  const parts = [];
  let open = false;
  for (const f of SETTINGS_FORM) {
    if (f.krbOnly && !(st && st.kerberos)) continue;
    if (f.section) {
      if (open) parts.push('</div></div>');
      parts.push(`<div class="panel"><h2>${esc(f.section)}</h2><div class="form">`);
      open = true;
      continue;
    }
    parts.push(`<label class="lbl" for="s-${f.k}">${esc(f.label)}</label>
      <div>${settingInput(f, s[f.k])}${f.desc ? `<div class="desc">${esc(f.desc)}</div>` : ''}</div>`);
  }
  if (open) parts.push('</div></div>');
  $('#tab-settings').innerHTML = `<div class="stack">
    ${parts.join('')}
    <div class="panel"><h2>Подключение к SFA</h2>
      <div class="form">
        <span class="lbl">Строка подключения</span>
        <div>${st?.sfa.configured ? `<code>${esc(st.sfa.conn)}</code>` : '<span class="missing">не задана</span>'}
          <div class="desc">Задаётся переменной окружения <code>SFA_CONN_STR</code> в файле <code>.env</code> и в экспорт не попадает. После изменения перезапустите контейнер.</div></div>
        <span></span><div><div class="row"><button class="btn" data-act="test-sfa" ${st?.sfa.configured ? '' : 'disabled'}>Проверить подключение</button>
          <button class="btn" data-act="sfa-diag" ${st?.sfa.configured ? '' : 'disabled'}>Диагностика</button></div>
          <div class="desc">Диагностика по шагам проверяет имя сервера, порт, версию SQL Server и TLS — без входа и записи.</div>
          <pre id="sfaDiag" class="mono small" hidden style="margin:10px 0 0;white-space:pre-wrap"></pre></div>
      </div>
    </div>
    ${krbPanel(st?.kerberos)}
    <div class="panel"><h2>Экспорт и импорт</h2>
      <p class="hint" style="margin-top:0">Файл содержит все настройки и маппинг (без паролей). Импорт полностью заменяет текущую конфигурацию.</p>
      <div class="row">
        <button class="btn" data-act="export">Экспортировать в JSON</button>
        <button class="btn" data-act="import">Импортировать из JSON…</button>
      </div>
    </div>
  </div>`;
}

function todayIso() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

function krbPanel(k) {
  if (!k) {
    return `<div class="panel" id="krbPanel"><h2>Доменная учётка (Kerberos)</h2>
      <p class="hint" style="margin:0">Выключено: в <code>SFA_CONN_STR</code> нет <code>Trusted_Connection=yes</code>.
      Если к SFA подключаетесь под SQL-логином, Kerberos не нужен.</p></div>`;
  }
  const p = k.password || {};
  const pb = PW_BADGE[p.level];
  const today = todayIso();
  return `<div class="panel" id="krbPanel"><h2>Доменная учётка (Kerberos)</h2>
    ${k.needs_password ? `<div class="banner err">${esc(k.problem_text)}</div>` : ''}
    <div class="form">
      <span class="lbl">Состояние</span>
      <div>${krbBadge(k)} ${k.principal ? `<code>${esc(k.principal)}</code>` : '<span class="missing">учётка не задана</span>'}
        ${k.notice ? `<div class="desc">Сообщение домена: ${esc(k.notice)}</div>` : ''}</div>
      <span class="lbl">Пароль</span>
      <div>${k.needs_password && k.keytab_found
        ? '<span class="muted">дата смены обновится, когда вы введёте новый пароль</span>'
        : `${pb ? `${badge(pb[0], pb[1])} ` : ''}${esc(pwText(p))}`}</div>
    </div>
    <form id="krbForm" class="form" autocomplete="off" style="margin-top:16px">
      <label class="lbl" for="krbPrincipal">Учётка</label>
      <div><input type="text" id="krbPrincipal" value="${esc(k.principal || '')}" placeholder="ivanov@CORP.EXAMPLE.RU" autocomplete="off" spellcheck="false">
        <div class="desc">С доменом полностью: <code>ivanov@CORP.EXAMPLE.RU</code>.</div></div>
      <label class="lbl" for="krbPassword">${k.needs_password || !k.keytab_found ? 'Пароль' : 'Новый пароль'}</label>
      <div><input type="password" id="krbPassword" autocomplete="new-password">
        <div class="desc">Пароль не сохраняется: по нему строится ключ (keytab), и приложение сразу проверяет вход в домен.
          Неверный пароль засчитывается домену как неудачная попытка входа.</div></div>
      <label class="lbl" for="krbChanged">Пароль сменён в домене</label>
      <div><input type="date" id="krbChanged" value="${today}" max="${today}">
        <div class="desc">От этой даты считается срок до следующей смены. Если вводите пароль, сменённый раньше, укажите ту дату.</div></div>
      <span></span>
      <div class="row"><button class="btn primary" type="submit" id="krbSubmit">Сохранить пароль и получить билет</button>
        <span id="krbMsg" class="small"></span></div>
    </form>
    <details style="margin-top:16px"><summary class="hint">Подробности</summary>
      <dl class="kv small" style="margin:8px 0 0">
        <dt>keytab</dt><dd><code>${esc(k.keytab)}</code>${k.keytab_found ? '' : ' <span class="missing">ещё не создан</span>'}</dd>
        <dt>krb5.conf</dt><dd>${esc(k.config || '—')}</dd>
        <dt>Последний kinit</dt><dd>${fmtDT(k.last_ok_at)}, обновление каждые ${k.refresh_min} мин</dd>
        ${k.last_error ? `<dt>Последняя ошибка</dt><dd class="missing">${esc(k.last_error)}</dd>` : ''}
      </dl>
      ${k.tickets && k.tickets.length ? `<pre class="mono small" style="margin:8px 0 0;white-space:pre-wrap">${esc(k.tickets.join('\n'))}</pre>` : ''}
      <button class="btn small" type="button" data-act="kinit" style="margin-top:8px">Проверить вход сейчас</button>
    </details>
  </div>`;
}

function settingsInput(e) {
  const el = e.target;
  const k = el.dataset.s;
  if (!k) return;
  const t = el.dataset.t;
  const s = S.cfg.settings;
  if (t === 'bool') {
    s[k] = el.checked;
    el.parentElement.lastChild.textContent = ` ${el.checked ? 'включено' : 'выключено'}`;
  } else if (t === 'int') {
    const n = parseInt(el.value, 10);
    el.classList.toggle('invalid', Number.isNaN(n));
    if (!Number.isNaN(n)) s[k] = n;
  } else if (t === 'tenors') {
    s[k] = el.value.split(/[\s,;]+/).map((x) => x.trim().toUpperCase()).filter(Boolean);
  } else {
    s[k] = el.value;
  }
  updateSavebar();
}

function exportConfig() {
  if (isDirty()) toast('Экспортируется сохранённая версия — несохранённые правки в файл не попадут');
  const a = document.createElement('a');
  a.href = '/api/config/export';
  a.download = '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function importConfig(file) {
  let body;
  try {
    body = JSON.parse(await file.text());
  } catch (e) {
    toast(`Это не JSON: ${e.message}`, 'err');
    return;
  }
  const cfg = body.config && !body.settings ? body.config : body;
  const n = (cfg.groups || []).length;
  if (!confirm(`Заменить текущую конфигурацию (${S.cfg.groups.length} групп) на импортированную из «${file.name}» (${n} групп)?${isDirty() ? '\nНесохранённые правки пропадут.' : ''}`)) return;
  try {
    const r = await api('/api/config/import', { method: 'POST', body });
    setConfig(r);
    hideErrors();
    toast(`Импортировано: ${r.config.groups.length} групп`, 'ok');
    await refreshStatus();
    render();
  } catch (e) {
    if (e.status === 422) showErrors('Импорт отклонён — ошибки в файле:', e.data.detail.errors);
    else toast(`Ошибка импорта: ${e.message}`, 'err');
  }
}

/* =====================================================================
   ЖУРНАЛ
   ===================================================================== */
async function loadLog() {
  const L = S.log;
  const q = new URLSearchParams();
  if (L.mode) q.set('mode', L.mode);
  try {
    if (L.sub === 'runs') L.runs = await api(`/api/log/runs?${q}`);
    else if (L.sub === 'sends') {
      if (L.insid) q.set('insid', L.insid);
      if (L.runId) q.set('run_id', L.runId);
      L.sends = await api(`/api/log/sends?${q}`);
    } else {
      if (L.insid) q.set('insid', L.insid);
      L.state = await api(`/api/state?${q}`);
    }
  } catch (e) {
    toast(`Журнал: ${e.message}`, 'err');
  }
  renderLog();
}

function renderLog() {
  const L = S.log;
  const el = $('#tab-log');
  const focused = document.activeElement && document.activeElement.id === 'logInsid';
  const filters = `<div class="row" style="margin-bottom:12px">
    <select id="logMode"><option value="">Все режимы</option>
      <option value="online" ${L.mode === 'online' ? 'selected' : ''}>Онлайн</option>
      <option value="history" ${L.mode === 'history' ? 'selected' : ''}>История</option></select>
    ${L.sub !== 'runs' ? `<input type="search" id="logInsid" placeholder="Поиск по инструменту" value="${esc(L.insid)}">` : ''}
    ${L.sub === 'sends' && L.runId ? `<span class="badge">запуск №${L.runId} <a href="#" data-act="clear-run">✕</a></span>` : ''}
    <button class="btn small" data-act="reload-log">Обновить</button>
    <span class="grow"></span>
    ${L.sub === 'state' ? `<button class="btn small danger" data-act="reset" data-mode="online">Забыть онлайн</button>
      <button class="btn small danger" data-act="reset" data-mode="history">Забыть историю</button>
      <button class="btn small danger" data-act="reset" data-mode="">Забыть всё</button>` : ''}
  </div>`;
  let body = '';
  if (L.sub === 'runs') {
    body = L.runs.length ? `<div class="table-wrap"><table>
      <thead><tr><th>№</th><th>Начало</th><th>Режим</th><th>Запуск</th><th>Статус</th><th class="num">Строк</th><th class="num">К отправке</th><th class="num">Отправлено</th><th>Сообщение</th></tr></thead>
      <tbody>${L.runs.map((r) => `<tr class="${r.sent ? 'clickable' : ''}" ${r.sent ? `data-act="open-run" data-id="${r.id}" title="Показать отправленное"` : ''}>
        <td class="muted">${r.id}</td><td class="nowrap">${fmtDT(r.started_at)}</td><td>${MODE[r.mode] || r.mode}</td>
        <td class="muted">${TRIGGER[r.trigger] || r.trigger}</td><td>${badge(r.status)}</td>
        <td class="num">${r.candidates}</td><td class="num">${r.to_send}</td><td class="num"><b>${r.sent || ''}</b></td>
        <td class="small">${esc(r.message || '')}</td></tr>`).join('')}</tbody></table></div>`
      : '<div class="empty">Запусков пока нет. По расписанию в журнал попадают отправки, ошибки и ежедневная история; «новых цен нет» раз в минуту не пишется.</div>';
  } else if (L.sub === 'sends') {
    body = L.sends.length ? `<div class="table-wrap"><table>
      <thead><tr><th>Отправлено</th><th>Режим</th><th>Причина</th><th>day</th><th>Инструмент</th><th>Рынок</th><th class="num">Цена</th><th class="num">Была</th><th>Валюта</th><th>Источник</th></tr></thead>
      <tbody>${L.sends.map((r) => `<tr>
        <td class="nowrap">${fmtDT(r.sent_at)}</td><td>${MODE[r.mode] || r.mode}</td><td>${badge(r.reason)}</td>
        <td class="nowrap">${fmtDT(r.day)}</td><td class="mono">${esc(r.insid)}</td><td class="mono">${esc(r.market)}</td>
        <td class="num">${fmtNum(r.price, 6).replace(/0+$/, '').replace(/,$/, '')}</td>
        <td class="num muted">${r.prev_price != null ? fmtNum(r.prev_price, 6).replace(/0+$/, '').replace(/,$/, '') : ''}</td>
        <td>${esc(r.curr)}</td><td class="small muted mono">${esc(r.source || '')}</td></tr>`).join('')}</tbody></table></div>`
      : '<div class="empty">Отправок нет.</div>';
  } else {
    body = `<p class="hint" style="margin-top:0">Память отправок — последнее отправленное значение по ключу «инструмент + рынок + дата».
      С ней сверяется каждая новая цена: совпадает — не отправляем. «Забыть» заставит отправить значения заново при следующем запуске.</p>` +
      (L.state.length ? `<div class="table-wrap"><table>
      <thead><tr><th>Инструмент</th><th>Рынок</th><th>Дата / ключ</th><th>Режим</th><th class="num">Цена</th><th>day</th><th>Отправлено</th><th></th></tr></thead>
      <tbody>${L.state.map((r) => `<tr>
        <td class="mono">${esc(r.insid)}</td><td class="mono">${esc(r.market)}</td>
        <td>${r.day_key === 'ONLINE' ? '<span class="muted">онлайн</span>' : fmtDT(r.day_key)}</td><td>${MODE[r.mode] || r.mode}</td>
        <td class="num">${fmtNum(r.price, 6).replace(/0+$/, '').replace(/,$/, '')}</td><td class="nowrap">${fmtDT(r.day)}</td>
        <td class="nowrap">${fmtDT(r.sent_at)}</td>
        <td><button class="btn small ghost danger" data-act="forget" data-insid="${esc(r.insid)}" data-mode="${esc(r.mode)}" title="Забыть этот инструмент">забыть</button></td></tr>`).join('')}</tbody></table></div>`
        : '<div class="empty">Память пуста.</div>');
  }
  el.innerHTML = `<div class="subtabs">
      <button data-sub="runs" class="${L.sub === 'runs' ? 'active' : ''}">Запуски</button>
      <button data-sub="sends" class="${L.sub === 'sends' ? 'active' : ''}">Отправки</button>
      <button data-sub="state" class="${L.sub === 'state' ? 'active' : ''}">Память отправок</button>
    </div>${filters}${body}`;
  if (focused) { const i = $('#logInsid'); i.focus(); i.setSelectionRange(i.value.length, i.value.length); }
}

async function resetState(mode, insid) {
  const what = insid ? `«${insid}» (${MODE[mode] || mode})` : (mode ? `всю память режима «${MODE[mode]}»` : 'всю память отправок');
  if (!confirm(`Забыть ${what}?\nПри следующем запуске эти цены будут отправлены в SFA заново.`)) return;
  try {
    const r = await api('/api/state/reset', { method: 'POST', body: { mode: mode || null, insid: insid || null } });
    toast(`Удалено записей: ${r.deleted}`, 'ok');
  } catch (e) {
    toast(e.message, 'err');
  }
  loadLog();
}

/* =====================================================================
   события
   ===================================================================== */
let insidTimer = null;

function bind() {
  $('#tabs').addEventListener('click', (e) => { const b = e.target.closest('button[data-tab]'); if (b) setTab(b.dataset.tab); });
  $('#btnSave').addEventListener('click', save);
  $('#btnRevert').addEventListener('click', revert);
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); save(); }
  });
  window.addEventListener('beforeunload', (e) => { if (isDirty()) { e.preventDefault(); e.returnValue = ''; } });

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-act]');
    if (!t) return;
    const act = t.dataset.act;
    if (act === 'close-errors') hideErrors();
    else if (act === 'reload-catalog') loadCatalog();
    else if (act === 'test-sfa') testSfa();
    else if (act === 'sfa-diag') sfaDiag();
    else if (act === 'kinit') kinit();
    else if (act === 'goto-krb') gotoKrb();
    else if (act === 'preview') doPreview(t.dataset.mode);
    else if (act === 'run') runNow(t.dataset.mode);
    else if (act === 'close-preview') { S.preview = null; renderPreview(); }
    else if (act === 'export') exportConfig();
    else if (act === 'import') { const f = $('#importFile'); f.value = ''; f.click(); }
    else if (act === 'reload-log') loadLog();
    else if (act === 'open-run') { S.log.sub = 'sends'; S.log.runId = Number(t.dataset.id); S.log.insid = ''; loadLog(); }
    else if (act === 'clear-run') { e.preventDefault(); S.log.runId = null; loadLog(); }
    else if (act === 'reset') resetState(t.dataset.mode, null);
    else if (act === 'forget') resetState(t.dataset.mode, t.dataset.insid);
  });

  $('#tab-overview').addEventListener('change', (e) => {
    if (e.target.dataset.act === 'only-send' && S.preview) { S.preview.onlySend = e.target.checked; renderPreview(); }
  });

  const map = $('#tab-mapping');
  map.addEventListener('click', mappingClick);
  map.addEventListener('input', mappingInput);
  map.addEventListener('change', (e) => { if (e.target.matches('select, input[type=checkbox], [data-g="code"], [data-g="decimals"]')) mappingInput(e); });

  const set = $('#tab-settings');
  set.addEventListener('input', settingsInput);
  set.addEventListener('change', settingsInput);
  set.addEventListener('submit', (e) => { if (e.target.id === 'krbForm') { e.preventDefault(); saveKrb(); } });
  $('#importFile').addEventListener('change', (e) => { const f = e.target.files[0]; if (f) importConfig(f); });

  const lg = $('#tab-log');
  lg.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-sub]');
    if (b) { S.log.sub = b.dataset.sub; if (b.dataset.sub !== 'sends') S.log.runId = null; loadLog(); }
  });
  lg.addEventListener('change', (e) => { if (e.target.id === 'logMode') { S.log.mode = e.target.value; loadLog(); } });
  lg.addEventListener('input', (e) => {
    if (e.target.id !== 'logInsid') return;
    S.log.insid = e.target.value.trim();
    clearTimeout(insidTimer);
    insidTimer = setTimeout(loadLog, 300);
  });
}

async function init() {
  bind();
  try {
    await Promise.all([loadConfig(), refreshStatus()]);
  } catch (e) {
    showErrors('Не удалось загрузить конфигурацию', [e.message]);
    return;
  }
  render();
  loadCatalog();
  setInterval(() => { if (!document.hidden && S.tab === 'overview') refreshStatus(); }, 15000);
}

init();
