// Планировщик (FR-TASK-008, FR-AST-002…005, FR-UI-021): задания (напоминания и запуски по cron или разово),
// календари с повесткой и записью событий, входящие события внешних систем (вебхуки и опрос).
import { admin, el, get, guard, head, objectView, on, opButton, post, register, section, shown, state, table, when } from '../lib.js';

let ctx = null;

register({ id: 'scheduler', title: 'Планировщик', order: 40, group: '', render });

on('schedule', () => { if (visible()) loadJobs(); });

const visible = () => Boolean(ctx && shown(ctx.ticket, ctx.node, ctx.mounted)); // при первой отрисовке узел ещё не на странице

async function render() {
  const jobs = el('div', {});
  const calendars = el('div', {});
  const events = el('div', {});
  const sources = el('div', {});
  const rules = el('div', {});
  const days = el('select', { style: { width: 'auto' }, onchange: () => loadEvents() }, [1, 7, 31].map((n) => el('option', { value: String(n), text: n + ' дн.' })));
  days.value = '7';
  ctx = { jobs, calendars, events, sources, rules, days, ticket: state.renderTicket, mounted: false, node: el('section', { class: 'wrap' },
    head('Задания планировщика', opButton('schedule', 'add', '+ задание'), el('button', { class: 'btn small', onclick: () => loadJobs(), text: 'обновить' })), jobs,
    head('Календари', opButton('calendar', 'write', '+ событие'), el('span', { class: 'muted', text: 'повестка на' }), days),
    el('div', { class: 'grid2' }, section('Календари', el('div', { class: 'row' }, opButton('calendar', 'refresh', 'обновить подписку')), calendars), section('События', events)),
    head('Входящие события внешних систем', opButton('trigger', 'poll', 'опросить источник')),
    el('div', { class: 'grid2' }, section('Источники', sources), section('Правила обработки и последние события', rules))) };
  await Promise.all([loadJobs(), loadCalendars(), loadEvents(), loadTriggers()]);
  ctx.mounted = true;
  return ctx.node;
}

/** Заменяет карточку-подробность внутри контейнера (одна на контейнер). */
function showDetails(container, title, value) {
  const card = el('div', { class: 'card' }, el('div', { class: 'view-head' }, el('h3', { text: title }), el('span', { class: 'grow' }), el('button', { class: 'btn small', onclick: () => card.remove(), text: 'закрыть' })), objectView(value));
  [...container.querySelectorAll(':scope > .card')].forEach((node) => node.remove());
  container.prepend(card);
  card.scrollIntoView({ block: 'nearest' });
}

async function loadJobs() {
  const rows = await get('/api/jobs?only_enabled=0').catch(() => []);
  if (!visible()) return;
  const headRow = el('tr', {}, ['', 'название', 'вид', 'расписание', 'следующий запуск', 'запусков', 'последний запуск', 'ошибка', ''].map((title) => el('th', { text: title })));
  const body = el('tbody', {}, rows.map((job) => {
    const run = el('button', { class: 'btn small', title: 'Запустить сейчас', onclick: () => guard(() => post('/api/jobs/' + job.id + '/run', {}), 'Запущено').then(loadJobs), text: 'сейчас' });
    const toggle = el('button', { class: 'btn small', onclick: () => guard(() => post('/api/jobs/' + job.id + '/enabled', { enabled: !job.enabled }), job.enabled ? 'Задание выключено' : 'Задание включено').then(loadJobs), text: job.enabled ? 'выключить' : 'включить' });
    return el('tr', { class: 'click', onclick: (e) => { if (!e.target.closest('button')) showDetails(ctx.jobs, job.title || job.id, job); } },
      el('td', {}, el('span', { class: 'dot' + (job.enabled ? ' ok' : ''), title: job.enabled ? 'включено' : 'выключено' })),
      el('td', {}, el('b', { text: job.title || '(без названия)' })),
      el('td', { text: job.kind === 'notify' ? 'напоминание' : 'запуск задачи' }),
      el('td', { class: 'mono', text: job.cron || job.at_text || '' }),
      el('td', { text: job.next_text || (job.next_run ? when(job.next_run) : '—') }),
      el('td', { text: String(job.runs ?? '') }),
      el('td', { text: when(job.last_run) }),
      el('td', { class: job.last_error ? 'mark bad' : 'muted', text: (job.last_error || '').slice(0, 80) || '—' }),
      el('td', {}, el('div', { class: 'row' }, run, toggle, opButton('schedule', 'remove', 'удалить', { job_id: job.id }, loadJobs))));
  }));
  ctx.jobs.replaceChildren(rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'Заданий нет — добавьте напоминание или регулярный запуск' }));
}

async function loadCalendars() {
  const rows = await admin('calendar', 'status').catch(() => []);
  if (!visible()) return;
  ctx.calendars.replaceChildren(table(rows, [['name', 'календарь'], ['kind', 'тип'], ['writable', 'запись'], ['fetched_at', 'обновлён']]));
}

async function loadEvents() {
  const start = new Date();
  start.setHours(0, 0, 0, 0);
  const end = new Date(start.getTime() + Number(ctx.days.value) * 86400000);
  const rows = await admin('calendar', 'events', { start: start.toISOString(), end: end.toISOString() }).catch(() => []);
  if (!visible()) return;
  ctx.events.replaceChildren(table(rows, [['start', 'когда'], ['title', 'название'], ['calendar', 'календарь']], (row) => showDetails(ctx.events, row.title || row.summary || 'событие', row)));
}

async function loadTriggers() {
  const [status, list, ruleRows] = await Promise.all([admin('trigger', 'status').catch(() => []), admin('trigger', 'list', { limit: 50 }).catch(() => []), admin('trigger', 'rules').catch(() => ({}))]);
  if (!visible()) return;
  ctx.sources.replaceChildren(table(status, undefined, (row) => showDetails(ctx.sources, row.name || row.id || 'источник', row)));
  ctx.rules.replaceChildren(el('div', {}, objectView(ruleRows), el('h3', { text: 'Последние события' }), table(list, undefined, (row) => showDetails(ctx.rules, 'событие', row))));
}
