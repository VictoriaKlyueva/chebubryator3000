// Проекты и память (FR-UI-021, FR-ROLE-009, FR-MEM-003, FR-MEM-008): доверие папкам проекта, рабочая область и blueprint,
// долговременная память, секреты коннекторов — только имена, значения не показываются (I-17).
import { admin, el, get, guard, head, kv, objectView, on, opButton, post, register, section, short, shown, state, table, when } from '../lib.js';

const TYPES = [['about_user', 'о владельце'], ['feedback', 'обратная связь'], ['project', 'о проекте'], ['reference', 'справка'], ['episode', 'эпизод'], ['playbook', 'пункт playbook']];
const NAMESPACES = [['personal', 'личная'], ['project', 'проект'], ['task', 'задача']];
let ctx = null;

register({ id: 'projects', title: 'Проекты и память', order: 50, group: '', render });

on('core', () => { if (visible()) loadAll(); });

const visible = () => Boolean(ctx && shown(ctx.ticket, ctx.node, ctx.mounted)); // при первой отрисовке узел ещё не на странице
const folder = () => ctx.path.value.trim() || '.';
const show = (value) => ctx.result.replaceChildren(value instanceof Node ? value : objectView(value));

async function render() {
  ctx = { ticket: state.renderTicket, mounted: false, path: el('input', { type: 'text', placeholder: 'путь к папке проекта на машине ядра', spellcheck: 'false' }), result: el('div', { class: 'tool result' }) };
  ctx.projects = el('div', {});
  ctx.memory = el('div', {});
  ctx.secrets = el('div', {});
  ctx.node = el('section', { class: 'wrap' },
    head('Проекты', el('span', { class: 'muted', text: 'доверие включает инструкции, навыки, хуки и MCP папки проекта' })), ctx.projects,
    section('Папка проекта: рабочая область и blueprint',
      el('div', { class: 'row' }, ctx.path,
        opButton('workspace', 'detect', 'что за папка', () => ({ root: folder() }), show),
        opButton('workspace', 'snapshots', 'снимки', () => ({ root: folder() }), show),
        opButton('workspace', 'locks', 'блокировки', () => ({ root: folder() }), show),
        opButton('blueprint', 'show', 'blueprint', () => ({ root: folder() }), show),
        opButton('blueprint', 'check', 'проверить готовность', () => ({ root: folder() }), show),
        opButton('blueprint', 'maintain', 'maintenance', () => ({ root: folder() }), show),
        opButton('blueprint', 'knowledge', 'что знает о проекте', () => ({ root: folder() }), show)),
      ctx.result),
    head('Память', opButton('memory', 'consolidate', 'укрупнить и почистить', { session_id: '' }), el('button', { class: 'btn small', onclick: () => loadMemory(), text: 'обновить' })), ctx.memory,
    head('Секреты коннекторов', opButton('secret', 'status', 'состояние хранилища'), opButton('secret', 'set', '+ записать секрет')), ctx.secrets);
  await loadAll();
  ctx.mounted = true;
  return ctx.node;
}

async function loadAll() {
  await Promise.all([loadProjects(), loadMemory(), loadSecrets()]);
}

async function loadProjects() {
  const rows = await get('/api/projects').catch(() => []);
  if (!visible()) return;
  const trust = (root, value) => guard(() => post('/api/projects/trust', { root, trusted: value }), value ? 'Папке доверяем' : 'Доверие снято').then(loadProjects);
  const input = el('input', { type: 'text', placeholder: 'путь к папке', spellcheck: 'false' });
  const form = el('div', { class: 'row' }, input, el('button', { class: 'btn primary', onclick: () => { if (input.value.trim()) return trust(input.value.trim(), true); return undefined; }, text: 'доверять папке' }));
  const headRow = el('tr', {}, ['проект', 'папка', 'доверие', ''].map((title) => el('th', { text: title })));
  const body = el('tbody', {}, rows.map((row) => el('tr', {},
    el('td', {}, el('b', { text: row.name || short(row.id, 20) }), el('div', { class: 'muted', text: short(row.id, 26) })),
    el('td', { class: 'mono', text: row.path }),
    el('td', {}, el('span', { class: 'mark ' + (row.trusted ? 'ok' : ''), text: row.trusted ? 'да' : 'нет' })),
    el('td', {}, el('button', { class: 'btn small' + (row.trusted ? ' danger' : ''), onclick: () => trust(row.path, !row.trusted), text: row.trusted ? 'снять доверие' : 'доверять' })))));
  ctx.projects.replaceChildren(form, rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'Проектов пока нет: они появляются, когда сессия работает в папке' }));
}

async function loadMemory() {
  const stats = await admin('memory', 'stats').catch(() => ({ enabled: false }));
  if (!visible()) return;
  if (stats.enabled === false) {
    ctx.memory.replaceChildren(section('Состояние', el('div', { class: 'empty', text: 'Память выключена в конфигурации (memory.write_policy: off)' })));
    return;
  }
  const namespace = el('select', { style: { width: 'auto' }, onchange: () => listRecords() }, el('option', { value: '', text: 'все области' }), NAMESPACES.map(([value, name]) => el('option', { value, text: name })));
  const type = el('select', {}, TYPES.map(([value, name]) => el('option', { value, text: name })));
  const space = el('select', {}, NAMESPACES.slice(0, 2).map(([value, name]) => el('option', { value, text: name })));
  const content = el('textarea', { rows: 3, placeholder: 'что запомнить: привычка, договорённость, правило практики…' });
  const query = el('input', { type: 'search', placeholder: 'поиск по смыслу и по словам — Enter' });
  const found = el('div', {});
  const records = el('div', {});
  const forget = (row) => opButton('memory', 'forget', 'забыть', { record_id: row.id }, () => loadMemory());
  const listRecords = async () => {
    const rows = await admin('memory', 'list', { limit: 50, include_inactive: false, ...(namespace.value ? { namespace: namespace.value } : {}) }).catch(() => []);
    const headRow = el('tr', {}, ['тип', 'текст', 'область', 'когда', ''].map((title) => el('th', { text: title })));
    const body = el('tbody', {}, rows.map((row) => el('tr', {},
      el('td', {}, el('span', { class: 'badge', text: (TYPES.find(([value]) => value === row.type) || [row.type])[1] || row.type || '' })),
      el('td', { text: row.content || row.text || '' }), el('td', { text: row.namespace || '' }), el('td', { text: when(row.created_at) }), el('td', {}, forget(row)))));
    records.replaceChildren(rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'Записей нет' }));
  };
  query.addEventListener('keydown', async (e) => {
    if (e.key !== 'Enter' || !query.value.trim()) return;
    const hits = await guard(() => admin('memory', 'search', { query: query.value.trim(), limit: 8 }));
    if (!hits) return;
    const flat = hits.map((hit) => ({ score: Number(hit.score || 0).toFixed(2), text: (hit.record || hit).content || '', id: (hit.record || hit).id || '' }));
    found.replaceChildren(el('h3', { text: 'Найдено: ' + flat.length }), flat.length ? table(flat, [['score', 'релевантность'], ['text', 'текст'], ['id', 'id']]) : el('div', { class: 'empty', text: 'ничего не найдено' }));
  });
  ctx.memory.replaceChildren(
    section('Состояние', kv([['записей всего', stats.total], ['активных', stats.active], ['групп', (stats.groups || []).length]])),
    section('Записать в память',
      el('div', { class: 'row' }, el('div', { class: 'grow' }, content), el('div', { class: 'field' }, el('label', { text: 'тип' }), type), el('div', { class: 'field' }, el('label', { text: 'область' }), space)),
      el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: async () => {
        if (!content.value.trim()) return;
        await guard(() => admin('memory', 'save', { content: content.value.trim(), type: type.value, namespace: space.value }), 'Запомнено');
        content.value = '';
        await loadMemory();
      }, text: 'запомнить' }))),
    section('Поиск', query, found),
    section('Записи', el('div', { class: 'row' }, namespace, opButton('memory', 'list', 'все записи в консоли')), records),
  );
  await listRecords();
}

async function loadSecrets() {
  const names = await get('/api/secrets').catch(() => []);
  if (!visible()) return;
  ctx.secrets.replaceChildren(el('p', { class: 'muted', text: 'Секреты коннекторов (GitHub, Jira, CalDAV, веб-поиск…) хранятся на хосте и не попадают в журнал, модель и песочницу. Значения не показываются никогда.' }),
    names.length ? el('div', { class: 'row' }, names.map((name) => el('span', { class: 'attach' }, name, opButton('secret', 'remove', '×', { name }, loadSecrets)))) : el('div', { class: 'empty', text: 'Секретов нет' }));
}
