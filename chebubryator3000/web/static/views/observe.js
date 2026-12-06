// Наблюдение (FR-OBS-001, FR-OBS-004, FR-OBS-005, FR-OBS-006, FR-OBS-007, FR-UI-014, FR-UI-022): расход и бюджеты, аудит, трассы с вводом и выводом модели,
// журналы ядра и демона, исполнение в песочнице. Всё — только чтение, кроме явных кнопок диагностики песочницы.
import { admin, el, fmt, get, guard, head, kv, money, objectView, opButton, opToolbar, register, section, short, table, tabs, when } from '../lib.js';

const PARTS = [['usage', 'расход'], ['audit', 'аудит'], ['traces', 'трассы'], ['logs', 'журналы'], ['sandbox', 'песочница']];
const SHOW = { usage, audit, traces, logs, sandbox };
let ctx = null;

register({ id: 'observe', title: 'Наблюдение', order: 90, group: 'Наблюдение', render });

async function render(params) {
  ctx = { body: el('div', {}), days: Number(params.get('days')) || 7, trace: params.get('trace_id') || '' };
  ctx.node = el('section', { class: 'wrap' }, head('Наблюдение'), tabs(PARTS, 'usage', (id) => show(id)), ctx.body);
  await show('usage');
  return ctx.node;
}

async function show(which) {
  [...ctx.node.querySelectorAll('.tab')].forEach((node, index) => node.classList.toggle('active', PARTS[index][0] === which));
  ctx.body.replaceChildren(el('div', { class: 'boot', text: 'Загрузка…' }));
  try {
    await SHOW[which](ctx.body);
  } catch (err) {
    ctx.body.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) }));
  }
}

const tile = (label, value) => el('div', { class: 'stat' }, el('b', { text: value }), el('span', { text: label }));

async function usage(box) {
  const data = await get('/api/dashboard?days=' + ctx.days);
  const today = (data.usage && data.usage.today) || {};
  const totals = (data.usage && data.usage.totals) || {};
  const days = el('select', { style: { width: 'auto' }, onchange: () => { ctx.days = Number(days.value); usage(box); } }, [1, 7, 30, 90].map((n) => el('option', { value: String(n), text: n + ' дн.' })));
  days.value = String(ctx.days);
  const tiles = el('div', { class: 'usage' },
    tile(money(today.cost) + ' $ · сегодня', fmt(today.tokens) + ' ток.'),
    tile(money(totals.cost) + ' $ · за ' + (data.usage && data.usage.days) + ' дн.', fmt(totals.tokens) + ' ток.'),
    tile('вызовов модели', fmt(totals.calls) + (totals.failures ? ' · ошибок ' + totals.failures : '')),
    tile('ходов сейчас', fmt(data.runs_active)), tile('ожидают ответа', fmt(data.pending)), tile('непрочитанных', fmt(data.notifications_unread)));
  const list = (rows, title) => el('div', {}, el('h3', { text: title }), rows && rows.length ? table(rows) : el('div', { class: 'empty', text: 'нет данных' }));
  const budgets = el('div', {}, el('h3', { text: 'Бюджеты' }), (data.budgets || []).length ? el('ul', {}, data.budgets.map((item) => el('li', {}, el('span', { class: 'badge', text: item.scope || '' }), ' ', el('span', { text: item.describe || JSON.stringify(item) })))) : el('div', { class: 'empty', text: 'бюджеты не заданы' }));
  const tasks = el('div', {}, el('h3', { text: 'Задачи по статусам' }), el('div', { class: 'row' }, Object.entries(data.tasks || {}).map(([status, count]) => el('span', { class: 'badge', text: status + ': ' + count }))));
  box.replaceChildren(el('div', { class: 'row' }, el('span', { class: 'muted', text: 'период' }), days), tiles, el('div', { class: 'grid2' },
    list((data.usage && data.usage.by_day) || [], 'По дням'), list((data.usage && data.usage.by_model) || [], 'По моделям'),
    list((data.usage && data.usage.by_purpose) || [], 'По назначению'), list((data.usage && data.usage.by_task) || [], 'По задачам'),
    list((data.usage && data.usage.by_project) || [], 'По проектам'), list((data.usage && data.usage.by_interface) || [], 'По каналам')), budgets, tasks);
}

async function audit(box) {
  const action = el('input', { type: 'search', placeholder: 'фильтр по действию (например gateway.)', oninput: () => list() });
  const limit = el('select', { style: { width: 'auto' }, onchange: () => list() }, [50, 200, 1000].map((n) => el('option', { value: String(n), text: n + ' записей' })));
  const out = el('div', {});
  const list = async () => {
    const rows = await get('/api/audit?limit=' + limit.value + (action.value.trim() ? '&action=' + encodeURIComponent(action.value.trim()) : '')).catch(() => []);
    const titles = ['seq', 'когда', 'действие', 'субъект', 'объект', 'подробности'];
    const body = el('tbody', {});
    rows.forEach((row) => body.appendChild(el('tr', {}, el('td', { class: 'mono', text: String(row.seq ?? '') }), el('td', { text: when(row.ts) }), el('td', { text: row.action || '' }),
      el('td', { text: (row.actor && (row.actor.name || row.actor.id)) || row.actor_id || '' }), el('td', { class: 'mono', text: short(row.object, 40) }), el('td', {}, row.detail && Object.keys(row.detail).length ? objectView(row.detail) : el('span', { class: 'muted', text: '—' })))));
    out.replaceChildren(rows.length ? el('table', { class: 'grid' }, el('thead', {}, el('tr', {}, titles.map((title) => el('th', { text: title })))), body) : el('div', { class: 'empty', text: 'записей нет' }));
  };
  box.replaceChildren(el('div', { class: 'row' }, action, limit, el('span', { class: 'muted', text: 'Журнал аудита неизменяемый: удалить запись может только владелец хранилища.' })), out);
  await list();
}

async function traces(box) {
  const pick = el('select', { style: { width: 'auto' }, onchange: () => draw() }, el('option', { value: '', text: 'выберите трассу' }));
  const out = el('div', {});
  const rows = await get('/api/traces?limit=400').catch(() => []);
  const ids = [...new Set(rows.map((row) => row.trace_id).filter(Boolean))];
  ids.forEach((id) => pick.appendChild(el('option', { value: id, text: short(id, 18) + ' · ' + rows.filter((row) => row.trace_id === id).length + ' спанов' })));
  if (ctx.trace && ids.includes(ctx.trace)) pick.value = ctx.trace;
  const draw = async () => {
    if (!pick.value) { out.replaceChildren(el('div', { class: 'empty', text: 'Трассы появляются после ходов с моделью и инструментами' })); return; }
    const view = await guard(() => get('/api/traces/view?trace_id=' + encodeURIComponent(pick.value)));
    if (!view) return;
    const headLine = kv([['трасса', view.trace_id], ['длительность', Math.round(view.duration_ms || 0) + ' мс'], ['стоимость', money(view.cost) + ' у.е.' + (view.cost_unknown ? ' (' + view.cost_unknown + ' вызовов без цены)' : '')],
      ['сессия', view.session_id || '—'], ['ход', view.run_id || '—'], ['задача', view.task ? (view.task.id + ' «' + (view.task.title || '') + '» · ' + view.task.status) : '—']]);
    out.replaceChildren(headLine, el('h3', { text: 'Дерево спанов' }), el('pre', { class: 'pre', text: view.tree || '(спанов нет)' }), el('h3', { text: 'События журнала (' + (view.events || []).length + ')' }), table(view.events || [], undefined, (event) => section('Событие', objectView(event))));
  };
  box.replaceChildren(el('div', { class: 'row' }, pick, el('span', { class: 'muted', text: ids.length + ' трасс' })), out);
  await draw();
}

async function logs(box) {
  const core = await admin('log', 'tail', { lines: 150 }).catch(() => []);
  const daemon = await admin('core', 'daemon_log', { lines: 80 }).catch(() => []);
  const block = (lines) => el('pre', { class: 'json', text: (Array.isArray(lines) ? lines : []).join('\n') || '(пусто)' });
  box.replaceChildren(el('div', { class: 'row' }, el('button', { class: 'btn small', onclick: () => logs(box), text: 'обновить' }), opButton('log', 'tail', 'больше строк'), opButton('core', 'daemon_log', 'журнал демона')),
    section('Журнал ядра (ядро)', block(core)), section('Журнал демона — запуск и остановка процесса', block(daemon)));
}

async function sandbox(box) {
  const [status, history] = await Promise.all([admin('sandbox', 'status').catch(() => ({})), admin('sandbox', 'history', { limit: 100 }).catch(() => [])]);
  const tools = opToolbar([['sandbox', 'run', 'выполнить команду'], ['sandbox', 'build', 'собрать образ']], { cwd: '.', timeout_s: 60 });
  box.replaceChildren(tools, section('Состояние', objectView(status)), section('Исполненные команды (' + history.length + ')', history.length ? table(history) : el('div', { class: 'empty', text: 'команд ещё не было' })));
}
