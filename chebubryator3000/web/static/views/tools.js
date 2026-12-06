// Разработка (FR-OBS-009, FR-UI-018, FR-UI-021, ADR-0022, ADR-0023, ADR-0024, ADR-0025): оценка качества (eval), blueprint окружения, процедуры, OpenSpec,
// аутбокс внешних записей, коннекторы и субъекты. Списки — здесь; остальное — формы операций по манифесту.
import { admin, el, head, objectView, opButton, opToolbar, register, section, short, table, tabs, when } from '../lib.js';

const PARTS = [['eval', 'оценка'], ['blueprint', 'blueprint'], ['procedure', 'процедуры'], ['openspec', 'OpenSpec'], ['outbox', 'аутбокс'], ['connectors', 'коннекторы и субъекты']];
const SHOW = { eval: evaluation, blueprint, procedure, openspec, outbox, connectors };
let ctx = null;

register({ id: 'tools', title: 'Разработка', order: 80, group: 'Управление', render });

async function render() {
  ctx = { body: el('div', {}), root: el('input', { type: 'text', placeholder: 'папка проекта на машине ядра', spellcheck: 'false' }) };
  ctx.node = el('section', { class: 'wrap' }, head('Разработка'), tabs(PARTS, 'eval', (id) => show(id)), ctx.body);
  await show('eval');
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

const folder = () => ctx.root.value.trim() || '.';

/** Список «домен.list» таблицей: строка кликабельна — подробности карточкой; ``extra`` — кнопки для каждой строки. */
async function listing(box, domain, titles, extra, args = {}) {
  const rows = await admin(domain, 'list', args).catch(() => []);
  const body = el('tbody', {});
  rows.forEach((row) => {
    const cells = titles.map(([key]) => el('td', { text: /_at$|^ts$/.test(key) ? when(row[key]) : String(row[key] ?? '') }));
    if (extra) cells.push(el('td', {}, extra(row)));
    body.appendChild(el('tr', { class: 'click', onclick: (e) => { if (!e.target.closest('button')) detail(box, row.title || row.id || domain, objectView(row)); } }, cells));
  });
  const headRow = el('tr', {}, titles.map(([, title]) => el('th', { text: title })));
  box.replaceChildren(rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'записей нет' }));
  return rows;
}

function detail(container, title, node) {
  const card = section(title, node);
  [...container.querySelectorAll(':scope > .card')].forEach((old) => old.remove());
  container.prepend(card);
  card.scrollIntoView({ block: 'nearest' });
}

async function evaluation(box) {
  const tools = opToolbar([['eval', 'run', 'прогнать набор'], ['eval', 'compare', 'сравнить отчёты'], ['eval', 'from_traces', 'черновик набора из журналов'], ['eval', 'show', 'отчёт текстом']]);
  const wrap = el('div', {});
  box.replaceChildren(tools, section('Отчёты', wrap));
  await listing(wrap, 'eval', [['id', 'отчёт'], ['dataset', 'набор'], ['pass1', 'pass@1'], ['created_at', 'создан']], (row) => opButton('eval', 'show', 'показать', { report_id: row.id }), { limit: 100 });
}

async function blueprint(box) {
  const tools = el('div', { class: 'row' }, ctx.root, opButton('blueprint', 'show', 'blueprint', () => ({ root: folder() })), opButton('blueprint', 'check', 'проверить готовность', () => ({ root: folder() })), opButton('blueprint', 'maintain', 'maintenance', () => ({ root: folder() })), opButton('blueprint', 'knowledge', 'что знает о проекте', () => ({ root: folder() })));
  box.replaceChildren(el('p', { class: 'muted', text: 'Blueprint — declare → initialize → verify: что нужно проекту до работы агента (ADR-0022). Проверка идёт в песочнице и ничего не меняет; maintenance — обновляет окружение командой проекта.' }), tools);
}

async function procedure(box) {
  const tools = opToolbar([['procedure', 'run_task', 'запустить процедуру задачи']]);
  const wrap = el('div', {});
  box.replaceChildren(tools, section('Запуски процедур', wrap));
  await listing(wrap, 'procedure', [['id', 'запуск'], ['status', 'статус'], ['task_id', 'задача'], ['created_at', 'когда']], (row) => el('div', { class: 'row' }, opButton('procedure', 'get', 'экземпляр', { run_id: row.id }), opButton('procedure', 'steps', 'шаги', { run_id: row.id }), opButton('procedure', 'resume', 'продолжить', { run_id: row.id }), opButton('procedure', 'cancel', 'отменить', { run_id: row.id })));
}

async function openspec(box) {
  const name = el('input', { type: 'text', placeholder: 'имя изменения' });
  const base = () => ({ root: folder(), name: name.value.trim() });
  const tools = el('div', { class: 'row' }, ctx.root, name,
    opButton('openspec', 'validate', 'проверить', base), opButton('openspec', 'index', 'индексировать', base), opButton('openspec', 'trace', 'след', base),
    opButton('openspec', 'complete', 'все ли задачи завершены', base), opButton('openspec', 'tick', 'отметить пункт', base), opButton('openspec', 'sync_tasks', 'создать задачи', base), opButton('openspec', 'resync', 'пересинхронизировать', base), opButton('openspec', 'archive', 'в архив', base));
  box.replaceChildren(el('p', { class: 'muted', text: 'OpenSpec: спецификации и задачи как файлы репозитория — требование → задача → ход → гейт (ADR-0024).' }), tools);
}

async function outbox(box) {
  const status = el('select', { style: { width: 'auto' }, onchange: () => load() }, ['', 'pending', 'approved', 'sending', 'sent', 'failed', 'cancelled'].map((value) => el('option', { value, text: value || 'все статусы' })));
  const wrap = el('div', {});
  const load = async () => {
    const rows = await admin('outbox', 'list', { limit: 100, ...(status.value ? { status: status.value } : {}) }).catch(() => []);
    const titles = [['id', 'запись'], ['connector', 'коннектор'], ['action', 'действие'], ['status', 'статус'], ['created_at', 'создано']];
    const body = el('tbody', {});
    rows.forEach((row) => {
      const actions = el('div', { class: 'row' }, opButton('outbox', 'deliver', 'отправить', { item_id: row.id }, load), opButton('outbox', 'retry', 'повторить', { item_id: row.id }, load), opButton('outbox', 'cancel', 'отменить', { item_id: row.id }, load));
      body.appendChild(el('tr', { class: 'click', onclick: (e) => { if (!e.target.closest('button')) detail(wrap, short(row.id, 30), objectView(row)); } }, titles.map(([key]) => el('td', {}, el('span', { text: key === 'created_at' ? when(row[key]) : String(row[key] ?? '') }))), el('td', {}, actions)));
    });
    wrap.replaceChildren(rows.length ? el('table', { class: 'grid' }, el('thead', {}, el('tr', {}, titles.map(([, title]) => el('th', { text: title })).concat(el('th', { text: 'действия' })))), body) : el('div', { class: 'empty', text: 'очередь пуста' }));
  };
  box.replaceChildren(el('div', { class: 'row' }, status, opButton('outbox', 'flush', 'отправить всё готовое')), el('p', { class: 'muted', text: 'Внешние записи (PR, задачи трекеров, календари) уходят только через аутбокс — после одобрения человеком и гейта (ADR-0023).' }), section('Очередь', wrap));
  await load();
}

async function connectors(box) {
  const [names, subjects] = await Promise.all([admin('connector', 'names').catch(() => []), admin('identity', 'list').catch(() => [])]);
  const tools = opToolbar([['connector', 'names', 'коннекторы'], ['identity', 'whoami', 'кто я'], ['identity', 'list', 'субъекты'], ['identity', 'roles', 'роли проекта']]);
  box.replaceChildren(tools, section('Коннекторы', el('div', { class: 'row' }, names.map((name) => el('span', { class: 'badge', text: name })))), section('Субъекты', table(subjects)));
}
