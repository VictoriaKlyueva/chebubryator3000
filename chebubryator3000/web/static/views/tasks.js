// Задачи (FR-TASK-001, FR-TASK-002, FR-TASK-003, FR-TASK-004, FR-TASK-007, FR-UI-021): доска по статусам и список, постановка задачи и подзадачи, карточка с
// критериями, комментариями и историей, переводы по статусам, назначение человеку, экспорт журнала задачи.
import { details, download, el, get, guard, head, modal, on, post, register, short, shown, state, table, tabs, toast, when } from '../lib.js';

const STATUSES = ['created', 'clarified', 'planned', 'assigned', 'in_progress', 'proposed', 'rework', 'blocked', 'done', 'cancelled', 'failed'];
const TITLES = { created: 'создана', clarified: 'уточнена', planned: 'запланирована', assigned: 'назначена', in_progress: 'в работе', proposed: 'на проверке', rework: 'доработка', blocked: 'заблокирована', done: 'выполнена', cancelled: 'отменена', failed: 'провалена' };
const PRIORITIES = [['urgent', 'срочно'], ['high', 'высокий'], ['normal', 'обычный'], ['low', 'низкий']];
const ALWAYS = ['created', 'in_progress', 'done']; // колонки доски, которые видны и пустыми
let ctx = null;

register({ id: 'tasks', title: 'Задачи', order: 30, group: '', render });

on('task', () => { if (visible()) load(); });

const visible = () => Boolean(ctx && shown(ctx.ticket, ctx.node, ctx.mounted)); // при первой отрисовке узел ещё не на странице
const statusName = (name) => TITLES[name] || name || '';
const toChat = (sessionId) => { window.location.hash = '#/chat?session=' + encodeURIComponent(sessionId); };

async function render(params) {
  const content = el('div', {});
  const status = el('select', { style: { width: 'auto' }, onchange: () => load() }, el('option', { value: '', text: 'все статусы' }), STATUSES.map((value) => el('option', { value, text: TITLES[value] })));
  const hidden = el('input', { type: 'checkbox', onchange: () => load() });
  const project = el('select', { style: { width: 'auto' }, onchange: () => load() });
  const search = el('input', { type: 'search', placeholder: 'поиск по названию и цели', oninput: () => load() });
  const modeTabs = tabs([['board', 'доска'], ['list', 'список']], params.get('view') === 'list' ? 'list' : 'board', (id) => { ctx.mode = id; load(); });
  ctx = { content, status, project, hidden, search, mode: params.get('view') === 'list' ? 'list' : 'board', ticket: state.renderTicket, mounted: false, node: el('section', { class: 'wrap' },
    head('Задачи', el('button', { class: 'btn primary', onclick: () => taskForm(null, load), text: '+ новая задача' })),
    el('div', { class: 'row' }, modeTabs, status, project, el('label', { class: 'check' }, hidden, 'и скрытые'), search), content) };
  await load();
  await fillProjects(project);
  ctx.mounted = true;
  return ctx.node;
}

async function fillProjects(select) {
  const rows = await get('/api/projects').catch(() => []);
  if (!visible()) return;
  const current = select.value;
  select.replaceChildren(el('option', { value: '', text: 'все проекты' }), ...rows.map((row) => el('option', { value: row.id, text: row.name || row.path || row.id })));
  select.value = rows.some((row) => row.id === current) ? current : '';
}

async function load() {
  const query = new URLSearchParams({ limit: '200' });
  if (ctx.status.value) query.set('status', ctx.status.value);
  if (ctx.hidden.checked) query.set('hidden', '1');
  if (ctx.project.value) query.set('project_id', ctx.project.value);
  const needle = ctx.search.value.trim().toLowerCase();
  const rows = (await get('/api/tasks?' + query).catch(() => [])).filter((row) => !needle || (row.title + ' ' + row.goal).toLowerCase().includes(needle));
  if (!visible()) return;
  if (ctx.mode === 'list') {
    ctx.content.replaceChildren(rows.length ? table(rows, [['id', 'id'], ['title', 'название'], ['status', 'статус'], ['kind', 'вид'], ['priority', 'приоритет'], ['assignee_id', 'исполнитель'], ['updated_at', 'изменена']], (row) => openTask(row.id)) : el('div', { class: 'empty', text: 'Задач нет' }));
    return undefined;
  }
  const groups = new Map(STATUSES.map((name) => [name, []]));
  rows.forEach((row) => (groups.get(row.status) || groups.get('created')).push(row));
  ctx.content.replaceChildren(el('div', { class: 'board' }, [...groups.entries()].filter(([name, items]) => items.length || ALWAYS.includes(name)).map(([name, items]) => el('div', { class: 'col' }, el('h4', {}, statusName(name), el('span', { text: String(items.length) })), ...items.map(taskCard)))));
  return undefined;
}

function taskCard(row) {
  // приоритет показываем, когда он выше обычного: «обычный» у каждой карточки — шум
  const priority = ['urgent', 'high'].includes(row.priority) ? el('span', { class: 'badge' + (row.priority === 'urgent' ? ' warn' : ''), text: (PRIORITIES.find(([value]) => value === row.priority) || [row.priority])[1] || row.priority }) : null;
  const who = row.assignee_kind === 'human' ? 'человеку · ' + short(row.assignee_id || '', 18) : 'агенту' + (row.assignee_role ? ' · ' + row.assignee_role : '');
  const node = el('div', { class: 'task', title: row.goal || '' }, priority, row.title || short(row.goal, 80), el('div', { class: 'muted', text: who + (row.project_id ? ' · ' + short(row.project_id, 14) : '') }));
  node.addEventListener('click', () => openTask(row.id));
  return node;
}

async function openTask(id) {
  const task = await guard(() => get('/api/tasks/' + id));
  if (!task || !visible()) return undefined;
  const refresh = async () => { await load(); return openTask(id); };
  const target = el('select', { style: { width: 'auto' } }, STATUSES.filter((name) => name !== task.status).map((name) => el('option', { value: name, text: TITLES[name] })));
  const reason = el('input', { placeholder: 'причина (для человека-исполнителя)' });
  const comment = el('textarea', { rows: 2, placeholder: 'новый комментарий' });
  const facts = [
    ['цель', task.goal || ''], ['описание', task.description || '—'], ['вид', task.kind + ' · приоритет ' + (task.priority || '—')],
    ['исполнитель', task.assignee_kind === 'human' ? 'человек ' + (task.assignee_id || '') : 'агент' + (task.assignee_role ? ' · ' + task.assignee_role : '')],
    ['срок', task.deadline ? when(task.deadline) : '—'], ['проект', task.project_id || '—'],
    ['создана', when(task.created_at) + ' · ' + short(task.id, 26)], ['расход', Object.keys(task.usage || {}).length ? (task.usage.input_tokens || 0) + ' ток. · ' + (task.usage.model_calls || 0) + ' выз. · ' + (task.usage.seconds || 0) + ' с' : '—'],
  ];
  const history = el('div', {}, (task.history || []).map((event) => el('div', { class: 'item' }, el('span', { text: when(event.time) + ' · ' + (((event.actor || {}).name) || (event.actor || {}).id || '') + ' · ' }), el('b', { text: (event.payload || {}).kind || event.type }))));
  const info = el('div', {},
    el('div', { class: 'row' }, el('span', { class: 'badge' + (task.status === 'done' ? ' ok' : ['failed', 'blocked'].includes(task.status) ? ' warn' : ''), text: statusName(task.status) }), task.session_id ? el('button', { class: 'btn small', onclick: () => toChat(task.session_id), text: 'открыть диалог' }) : el('span', { class: 'muted', text: 'без сессии' })),
    el('dl', { class: 'kv' }, facts.flatMap(([key, value]) => [el('dt', { text: key }), el('dd', { text: String(value) })])),
    el('h3', { text: 'Критерии приёмки' }), el('ul', {}, (task.criteria || []).map((item) => el('li', { text: (item.done || item.status === 'done' || item.passed ? '[x] ' : '[ ] ') + (item.text || item.title || JSON.stringify(item)) }))),
    el('h3', { text: 'Подзадачи' }), el('ul', {}, (task.subtasks || []).map((sub) => el('li', {}, el('button', { class: 'btn link', onclick: () => openTask(sub.id), text: sub.title || sub.id }), ' · ' + statusName(sub.status)))),
    details('Гейты (' + (task.gate_results || []).length + ')', el('pre', { class: 'json', text: JSON.stringify(task.gate_results || [], null, 1) })),
    details('История (' + (task.history || []).length + ')', history));
  const actions = el('div', {},
    el('h3', { text: 'Действия' }),
    el('div', { class: 'row' },
      el('button', { class: 'btn', onclick: () => taskForm(task, refresh), text: 'изменить' }),
      el('button', { class: 'btn', onclick: () => taskForm(null, refresh, task.id), text: 'подзадача' }),
      el('button', { class: 'btn', onclick: () => exportTask(task), text: 'экспорт' }),
      el('button', { class: 'btn', onclick: () => continueInChat(task), text: 'новый диалог по задаче' })),
    el('div', { class: 'field' }, el('label', { text: 'Перевести в статус' }), el('div', { class: 'row' }, target, reason, el('button', { class: 'btn primary', onclick: async () => {
      const moved = await guard(() => post('/api/tasks/' + task.id + '/transition', { target: target.value, reason: reason.value.trim(), session_id: task.session_id || '' }), 'Статус: ' + statusName(target.value));
      if (moved) await refresh();
    }, text: 'перевести' }))),
    el('h3', { text: 'Комментарии (' + (task.comments || []).length + ')' }),
    el('div', {}, (task.comments || []).map((note) => el('div', { class: 'item' }, el('span', { text: when(note.created_at) + ' · ' + (((note.actor || {}).name) || '') + ' · ' }), el('b', { text: note.body || note.text || '' })))),
    comment,
    el('button', { class: 'btn', onclick: async () => {
      if (!comment.value.trim()) return;
      const added = await guard(() => post('/api/tasks/' + task.id + '/comments', { body: comment.value.trim() }), 'Комментарий добавлен');
      if (added) await refresh();
    }, text: 'добавить комментарий' }));
  const panel = el('div', { class: 'card' }, el('div', { class: 'view-head' }, el('h2', { text: task.title || short(task.goal, 60) }), el('span', { class: 'grow' }), el('button', { class: 'btn small', onclick: () => panel.remove(), text: 'закрыть' })), el('div', { class: 'split' }, info, actions));
  [...ctx.content.querySelectorAll('.card')].forEach((node) => node.remove());
  ctx.content.prepend(panel);
  panel.scrollIntoView({ block: 'start' });
  return undefined;
}

function taskForm(parent, onDone, parentId = '') {
  const base = parent || {};
  const title = el('input', { type: 'text', value: base.title || '', placeholder: 'название' });
  const goal = el('textarea', { rows: 3, value: base.goal || '', placeholder: 'что нужно сделать *' });
  const description = el('textarea', { rows: 2, value: base.description || '', placeholder: 'описание, контекст' });
  const priority = el('select', {}, PRIORITIES.map(([value, name]) => el('option', { value, text: name })));
  priority.value = base.priority || 'normal';
  const assignee = el('input', { type: 'text', value: base.assignee_kind === 'human' ? base.assignee_id || '' : '', placeholder: 'идентификатор человека-исполнителя (пусто — агенту)' });
  const kind = el('input', { type: 'text', value: base.kind || 'free_request', placeholder: 'вид задачи' });
  const hidden = el('input', { type: 'checkbox', checked: Boolean(base.hidden) });
  const role = el('input', { type: 'text', value: '', placeholder: 'роль из фреймворка' });
  const card = el('div', { class: 'card' }, el('h3', { text: parent ? 'Изменить задачу' : parentId ? 'Новая подзадача' : 'Новая задача' }),
    el('div', { class: 'field' }, el('label', { text: 'Название' }), title),
    el('div', { class: 'field' }, el('label', { text: 'Цель' + (parent ? '' : ' *') }), goal),
    el('div', { class: 'field' }, el('label', { text: 'Описание' }), description),
    el('div', { class: 'grid2' }, el('div', { class: 'field' }, el('label', { text: 'Приоритет' }), priority), el('div', { class: 'field' }, el('label', { text: 'Исполнитель' }), assignee)),
    parent ? null : el('div', { class: 'grid2' }, el('div', { class: 'field' }, el('label', { text: 'Вид' }), kind), el('div', { class: 'field' }, el('label', { text: 'Роль' }), role)),
    parent ? null : el('label', { class: 'check' }, hidden, 'скрытая задача (не на доске)'),
    el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: async () => {
      if (!parent && !goal.value.trim()) return toast('Опишите цель задачи', 'warn');
      const made = parent
        ? await guard(() => post('/api/tasks/' + parent.id + '/update', { title: title.value.trim(), goal: goal.value.trim(), description: description.value.trim(), priority: priority.value, assignee: assignee.value.trim() }), 'Задача изменена')
        : await guard(() => post('/api/tasks', { goal: goal.value.trim(), title: title.value.trim(), kind: kind.value.trim() || 'free_request', description: description.value.trim(), priority: priority.value, hidden: hidden.checked, assignee: assignee.value.trim(), parent: parentId, role: role.value.trim(), session_id: base.session_id || '' }), 'Задача создана');
      if (!made) return undefined;
      card.remove();
      return onDone(made);
    }, text: parent ? 'Сохранить' : 'Создать' }), el('button', { class: 'btn', onclick: () => card.remove(), text: 'Отмена' })));
  [...ctx.content.querySelectorAll('.card')].forEach((node) => node.remove());
  ctx.content.prepend(card);
  (parent ? title : goal).focus();
}

async function exportTask(task) {
  const bundle = await guard(() => get('/api/tasks/' + task.id + '/export'));
  if (bundle) { download('chebubryator3000-task-' + task.id + '.json', bundle); toast('Экспорт скачан: событий ' + bundle.events.length, 'ok'); }
}

/** Новый диалог по задаче: агент работает в папке проекта — её спрашиваем, а не оставляем пустой (иначе сессия
 * окажется в каталоге ядра). Подсказка — папка проекта задачи или последней сессии. */
async function continueInChat(task) {
  const [projects, sessions] = await Promise.all([get('/api/projects').catch(() => []), get('/api/sessions?limit=20').catch(() => [])]);
  const known = projects.find((row) => row.id === task.project_id);
  const last = sessions.find((row) => row.cwd);
  const cwd = el('input', { type: 'text', spellcheck: 'false', value: known ? known.path : last ? last.cwd : '', placeholder: 'путь к папке проекта' });
  const box = modal({ title: 'Новый диалог по задаче', body: el('div', { class: 'form' }, el('div', { class: 'field' }, el('label', { text: 'Папка проекта *' }), cwd, el('div', { class: 'hint', text: 'В этой папке агент читает и меняет файлы; задача будет привязана к диалогу.' }))) });
  box.box.appendChild(el('div', { class: 'row right' }, el('button', { class: 'btn', onclick: box.close, text: 'Отмена' }), el('button', { class: 'btn primary', onclick: async () => {
    if (!cwd.value.trim()) return toast('Укажите папку проекта', 'warn');
    const made = await guard(() => post('/api/sessions', { interface: 'web', title: 'Задача: ' + (task.title || short(task.goal, 30)), task_id: task.id, cwd: cwd.value.trim(), mode: 'default' }));
    if (!made) return;
    box.close();
    toChat(made.id);
  }, text: 'Создать' })));
  cwd.focus();
}
