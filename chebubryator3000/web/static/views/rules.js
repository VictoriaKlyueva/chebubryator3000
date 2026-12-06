// Правила (FR-UI-018, FR-UI-021, FR-ROLE-008, FR-FW-005): права на инструменты, точки решений «код — модель»,
// конфигурация ядра и бюджеты. Правило собирается формой; открытое изменение прав спрашивает подтверждение (I-09).
import { admin, confirmDialog, el, get, guard, head, objectView, opButton, register, section, table, tabs } from '../lib.js';

const PARTS = [['rules', 'права'], ['decisions', 'точки решений'], ['config', 'конфигурация'], ['budgets', 'бюджеты']];
const SHOW = { rules, decisions, config, budgets };
const EFFECTS = [['deny', 'запрещено'], ['ask', 'спрашивать подтверждение'], ['allow', 'разрешено']];
const SCOPES = [['system', 'в системе — для всех сессий'], ['project', 'в проекте'], ['session', 'в одной сессии']];
let ctx = null;

register({ id: 'rules', title: 'Правила', order: 70, group: 'Управление', render });

async function render(params) {
  ctx = { body: el('div', {}), session: params.get('session_id') || '' };
  ctx.node = el('section', { class: 'wrap' }, head('Правила и решения'), tabs(PARTS, 'rules', (id) => show(id)), ctx.body);
  await show('rules');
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

const field = (label, input, hint = '') => el('div', { class: 'field' }, el('label', { text: label }), input, hint ? el('div', { class: 'hint', text: hint }) : null);
const selectOf = (pairs, value) => {
  // без значения (или с отсутствующим в списке) выбирается первый вариант: «ничего не выбрано» у select не бывает
  const node = el('select', {}, pairs.map(([id, title]) => el('option', { value: id, text: title })));
  node.value = pairs.some(([id]) => id === value) ? value : (pairs[0] ? pairs[0][0] : '');
  return node;
};
const list = (text) => text.split(/[\n,]+/).map((item) => item.trim()).filter(Boolean);

async function rules(box) {
  const rows = await admin('rule', 'list', { active: false }).catch(() => []);
  const titles = ['', 'эффект', 'инструменты', 'название', 'образцы', 'область', 'источник', 'приоритет', 'действия'];
  const body = el('tbody', {});
  rows.forEach((row) => {
    const active = row.active !== false;
    const state = el('span', { class: 'dot' + (active ? ' ok' : ''), title: active ? 'действует' : 'деактивировано' });
    const effect = el('span', { class: 'badge ' + (row.effect === 'allow' ? 'ok' : 'warn'), text: (EFFECTS.find(([value]) => value === row.effect) || [row.effect])[1] || '' });
    const actions = el('div', { class: 'row' }, active ? opButton('rule', 'remove', 'деактивировать', { rule_id: row.id }, () => rules(box)) : null, opButton('rule', 'check', 'проверить вызов', { session_id: row.session_id || ctx.session || '' }));
    body.appendChild(el('tr', {}, el('td', {}, state), el('td', {}, effect), el('td', { text: (row.tools || []).join(', ') }), el('td', { text: row.title || '' }), el('td', { class: 'mono', text: (row.match || row.commands || []).join('  ') }), el('td', { text: row.scope || '' }), el('td', { text: row.source || '' }), el('td', { text: String(row.priority ?? '') }), el('td', {}, actions)));
  });
  const headRow = el('tr', {}, titles.map((title) => el('th', { text: title })));
  box.replaceChildren(
    el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: () => ruleForm(box), text: '+ правило' }), opButton('rule', 'add', '+ правило (JSON)'), opButton('rule', 'check', 'проверить вызов инструмента', { session_id: ctx.session }),
      el('span', { class: 'muted', text: 'Цепочка правил: конфиг владельца → система → фреймворки → проект → сессия → разовые гранты. Запрещено не перекрывается, потолки только ужесточаются (I-09).' })),
    rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'Правил нет: действуют режим и потолки конфигурации' }));
}

/** Правило формы: эффект, инструменты, образцы аргументов и область — добавляется после подтверждения. */
async function ruleForm(box) {
  const [sessions, projects] = await Promise.all([get('/api/sessions?limit=60').catch(() => []), get('/api/projects').catch(() => [])]);
  const scope = selectOf(SCOPES, ctx.session ? 'session' : 'system');
  const session = selectOf(sessions.map((item) => [item.id, (item.title || item.id) + ' · ' + item.id.slice(-6)]), ctx.session);
  const project = selectOf(projects.map((item) => [item.id, item.name || item.path || item.id]));
  const target = el('span', {});
  const redraw = () => target.replaceChildren(scope.value === 'session' ? session : scope.value === 'project' ? project : el('span', { class: 'muted', text: 'для всех сессий владельца' }));
  scope.addEventListener('change', redraw);
  redraw();
  const effect = selectOf(EFFECTS, 'deny');
  const tools = el('input', { type: 'text', spellcheck: 'false', placeholder: 'shell, fs_write, web_search' });
  const title = el('input', { type: 'text', placeholder: 'название — чтобы понять, откуда правило' });
  const match = el('input', { type: 'text', spellcheck: 'false', placeholder: 'git push*, rm -rf*' });
  const mode = selectOf([['', 'чтение и запись'], ['read', 'только чтение'], ['write', 'только запись']]);
  const card = el('div', { class: 'card' }, el('h3', { text: 'Новое правило' }),
    el('p', { class: 'muted', text: 'Правило действует сразу. «Запрещено» нельзя перекрыть разрешением ниже по цепочке; правило-потолок ужесточает все нижние области.' }),
    el('div', { class: 'grid2' }, field('Эффект *', effect), field('Инструменты', tools, 'Через запятую; пусто — все инструменты.')),
    el('div', { class: 'grid2' }, field('Название', title), field('Образцы аргументов', match, 'Через запятую: префикс команды или шаблон пути. Пусто — любые аргументы.')),
    el('div', { class: 'grid2' }, field('Вид доступа', mode), field('Область *', el('div', { class: 'row' }, scope, target))),
    el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: async () => {
      const rule = { effect: effect.value, ...(title.value.trim() ? { title: title.value.trim() } : {}), ...(list(tools.value).length ? { tools: list(tools.value) } : {}), ...(list(match.value).length ? { match: list(match.value) } : {}), ...(mode.value ? { mode: mode.value } : {}) };
      const what = (EFFECTS.find(([value]) => value === effect.value) || [effect.value])[1] + (rule.tools ? ' ' + rule.tools.join(', ') : ' все инструменты') + (rule.match ? ' для «' + rule.match.join('», «') + '»' : '') + ' · ' + (SCOPES.find(([value]) => value === scope.value) || [scope.value])[1];
      if (!(await confirmDialog(what + '. Добавить правило?', { ok: 'Добавить', danger: false }))) return;
      const made = await guard(() => admin('rule', 'add', { rule, scope: scope.value, session_id: scope.value === 'session' ? session.value : '', project_id: scope.value === 'project' ? project.value : '' }), 'Правило добавлено');
      if (!made) return;
      card.remove();
      await rules(box);
    }, text: 'Добавить правило' }), el('button', { class: 'btn', onclick: () => card.remove(), text: 'Отмена' })));
  [...box.querySelectorAll(':scope > .card')].forEach((node) => node.remove());
  box.prepend(card);
  card.scrollIntoView({ block: 'nearest' });
}

async function decisions(box) {
  const data = await admin('decision', 'list').catch(() => ({}));
  const points = data.points || [];
  const titles = ['точка', 'вопрос', 'по умолчанию', 'сейчас', 'допустимо', 'действия'];
  const body = el('tbody', {});
  points.forEach((row) => {
    const now = el('span', { class: 'mark ' + (row.changed ? 'warn' : ''), text: (row.decider || '') + (row.changed ? ' · изменено' : '') });
    const actions = el('div', { class: 'row' }, opButton('decision', 'bind', 'назначить', { point: row.id }), opButton('decision', 'unbind', 'снять', { point: row.id }));
    body.appendChild(el('tr', {}, el('td', {}, el('b', { text: row.id }), el('div', { class: 'muted', text: row.key || '' })), el('td', { text: row.question || '' }), el('td', { text: row.default || '' }), el('td', {}, now), el('td', { text: (row.allowed || []).join(', ') }), el('td', {}, actions)));
  });
  const headRow = el('tr', {}, titles.map((title) => el('th', { text: title })));
  const note = el('p', { class: 'muted', text: 'Заявленный уровень агентности: ' + (data.declared_level || '—') + '. Границу «код — модель» двигает только человек; решатель «модель» — только с отчётом оценки.' });
  box.replaceChildren(note, points.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'точек нет' }));
}

async function config(box) {
  const data = await admin('config', 'get').catch(() => ({}));
  const tools = el('div', { class: 'row' }, opButton('config', 'set', 'изменить ключ'), el('span', { class: 'muted', text: 'Изменение вступает в силу после перезапуска ядра (Настройки → Ядро).' }));
  box.replaceChildren(tools, objectView(data));
}

async function budgets(box) {
  const rows = await admin('budget', 'status').catch(() => []);
  const tools = el('div', { class: 'row' }, opButton('budget', 'set', 'задать лимиты области'), el('span', { class: 'muted', text: 'Лимиты по токенам, деньгам, шагам и времени; исчерание — остановка вызовов модели.' }));
  box.replaceChildren(tools, rows.length ? table(rows, undefined, (row) => section('Бюджет', objectView(row))) : el('div', { class: 'empty', text: 'Бюджеты не заданы' }));
}
