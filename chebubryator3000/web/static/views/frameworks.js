// Фреймворки и расширения (FR-FW-008, FR-FW-009, FR-FW-011, FR-FW-014, FR-FW-022, FR-EXT-002, FR-EXT-006, FR-UI-018, FR-UI-021,
// FR-UI-026, FR-UI-027): создание фреймворков по форме и по описанию, регистрация бандлов, установка с параметрами и
// активация (доверие — решение человека), профили агентов, навыки, расширения-плагины, MCP-серверы — добавление,
// проверка и вход через браузер, хуки.
import { admin, confirmDialog, details, el, errorNode, get, guard, head, objectView, op, opButton, post, register, section, short, table, tabs, toast } from '../lib.js';

const PARTS = [['frameworks', 'фреймворки'], ['mcp', 'MCP'], ['profiles', 'профили'], ['skills', 'навыки'], ['plugins', 'расширения'], ['hooks', 'хуки']];
const STATUS = { draft: 'черновик', validated: 'проверен', active: 'действует', archived: 'в архиве' };
const TRUST = { trusted: 'активирован владельцем', untrusted: 'ждёт решения владельца' };
const SOURCES = { config: 'владелец', project: 'проект' };
const EFFECTS = [['deny', 'запрещено'], ['ask', 'спрашивать'], ['allow', 'разрешено']];
const TRANSLIT = { а: 'a', б: 'b', в: 'v', г: 'g', д: 'd', е: 'e', ё: 'e', ж: 'zh', з: 'z', и: 'i', й: 'y', к: 'k', л: 'l', м: 'm', н: 'n', о: 'o', п: 'p', р: 'r', с: 's', т: 't', у: 'u', ф: 'f', х: 'kh', ц: 'ts', ч: 'ch', ш: 'sh', щ: 'shch', ъ: '', ы: 'y', ь: '', э: 'e', ю: 'yu', я: 'ya' };
const MCP_PRESETS = [
  ['', 'свой сервер', null],
  ['github', 'GitHub — удалённый MCP-сервер', { name: 'github', url: 'https://api.githubcopilot.com/mcp/', headers: { Authorization: 'Bearer ${GITHUB_TOKEN}' } }, 'Ключ GitHub (тонкий или классический токен) запишите заранее в «Секреты коннекторов» под именем GITHUB_TOKEN. Если сервер отвечает 403 «access denied» ещё до проверки ключа, он закрыт для вашей сети или региона — пользуйтесь инструментами коннектора GitHub (github_*).'],
  ['atlassian', 'Atlassian — Jira и Confluence', { name: 'atlassian', url: 'https://mcp.atlassian.com/v1/mcp', auth: 'oauth' }, 'Вход через браузер учётной записью Atlassian: после добавления нажмите «Войти» и подтвердите доступ на странице Atlassian.'],
];
let ctx = null;

register({ id: 'frameworks', title: 'Фреймворки', order: 60, group: '', render });

async function render() {
  ctx = { body: el('div', {}) };
  ctx.node = el('section', { class: 'wrap' }, head('Фреймворки и расширения',
    el('button', { class: 'btn primary', onclick: () => show('frameworks').then(() => createFramework(ctx.body)), text: '+ создать фреймворк' })),
    tabs(PARTS, 'frameworks', (id) => show(id)), ctx.body);
  await show('frameworks');
  return ctx.node;
}

async function show(which) {
  [...ctx.node.querySelectorAll('.tab')].forEach((node, index) => node.classList.toggle('active', PARTS[index][0] === which));
  ctx.body.replaceChildren(el('div', { class: 'boot', text: 'Загрузка…' }));
  try {
    await { frameworks, mcp, profiles, skills, plugins, hooks }[which](ctx.body);
  } catch (err) {
    ctx.body.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) }));
  }
}

/** Карточка-подробность: одна на контейнер, открывается в его начале. */
function detail(container, title, node) {
  const card = el('div', { class: 'card' }, el('div', { class: 'view-head' }, el('h3', { text: title }), el('span', { class: 'grow' }), el('button', { class: 'btn small', onclick: () => card.remove(), text: 'закрыть' })), node);
  [...container.querySelectorAll(':scope > .card')].forEach((old) => old.remove());
  container.prepend(card);
  card.scrollIntoView({ block: 'nearest' });
}

const field = (label, input, hint = '') => el('div', { class: 'field' }, el('label', { text: label }), input, hint ? el('div', { class: 'hint', text: hint }) : null);
const slug = (text) => text.toLowerCase().split('').map((ch) => TRANSLIT[ch] ?? ch).join('').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
const list = (text) => text.split(/[\n,]+/).map((item) => item.trim()).filter(Boolean);
const options = (name, arg) => (arg ? arg.options || [] : []).map((item) => [item.value, item.title]);
const selectOf = (pairs, value) => {
  // без значения (или с отсутствующим в списке) выбирается первый вариант: «ничего не выбрано» у select не бывает
  const node = el('select', {}, pairs.map(([id, title]) => el('option', { value: id, text: title })));
  node.value = pairs.some(([id]) => id === value) ? value : (pairs[0] ? pairs[0][0] : '');
  return node;
};

// --- фреймворки -----------------------------------------------------------------------------------------------------------
async function frameworks(box) {
  const [rows, projects, sessions] = await Promise.all([get('/api/frameworks'), get('/api/projects').catch(() => []), get('/api/sessions?limit=30').catch(() => [])]);
  const headRow = el('tr', {}, ['фреймворк', 'версия', 'состояние', 'установлен', 'активен', 'доверие', 'действия'].map((title) => el('th', { text: title })));
  const body = el('tbody', {}, rows.map((row) => {
    const active = Boolean(row.is_active || row.active);
    const install = () => installDialog(row, box, sessions, projects);
    const activate = async () => {
      const summary = await guard(() => admin('framework', 'trust', { framework_id: row.id }));
      if (!summary) return;
      if (await confirmDialog('Активировать «' + row.name + '»? Активация означает доверие: ' + summaryText(summary), { ok: 'Активировать', title: 'Доверие фреймворку' })) await guard(() => post('/api/frameworks/' + encodeURIComponent(row.id) + '/activate', {}), 'Фреймворк активирован').then(() => frameworks(box));
    };
    return el('tr', {},
      el('td', {}, el('b', { text: row.name }), el('div', { class: 'muted', text: row.id + (row.description ? ' · ' + short(row.description, 110) : '') })),
      el('td', { text: row.current_version || '' }),
      el('td', {}, el('span', { class: 'badge' + (row.status === 'active' ? ' ok' : ' warn'), text: STATUS[row.status] || row.status || '' })),
      el('td', {}, el('span', { class: 'mark ' + (row.installed ? 'ok' : ''), text: row.installed ? 'да' : 'нет' })),
      el('td', {}, el('span', { class: 'mark ' + (active ? 'ok' : ''), text: active ? 'да' : 'нет' })),
      el('td', { text: TRUST[row.trust] || row.trust || '' }),
      el('td', {}, el('div', { class: 'row' },
        el('button', { class: 'btn small', onclick: install, text: 'установить' }),
        active ? null : el('button', { class: 'btn small', title: 'Активация — с подтверждением доверия человеком', onclick: activate, text: 'активировать' }),
        opButton('framework', 'manifest', 'манифест', { framework_id: row.id }),
        opButton('framework', 'trust', 'что просит', { framework_id: row.id }),
        opButton('framework', 'validate', 'проверить', { framework_id: row.id }),
        opButton('framework', 'mast', 'MAST', { framework_id: row.id }),
        opButton('framework', 'versions', 'версии', { framework_id: row.id }),
        opButton('framework', 'deactivate', 'деактивировать', { framework_id: row.id }, () => frameworks(box)),
        opButton('framework', 'archive', 'в архив', { framework_id: row.id }, () => frameworks(box)),
        opButton('framework', 'rollback', 'откатить', { framework_id: row.id }))));
  }));
  box.replaceChildren(
    el('div', { class: 'row' }, opButton('framework', 'register', '+ зарегистрировать манифест или бандл'),
      el('button', { class: 'btn', onclick: () => createFramework(box), text: '+ создать по форме' }),
      el('button', { class: 'btn', onclick: () => synthesize(box), text: '+ создать по описанию' }),
      opButton('framework', 'explain', 'действующий набор сессии')),
    rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'Фреймворков нет' }),
    section('Установки по областям', el('div', { class: 'row' }, el('button', { class: 'btn small', onclick: async () => {
      const items = await guard(() => admin('framework', 'installations', {}));
      if (!items) return;
      const rows2 = el('tbody', {}, items.map((item) => el('tr', {}, el('td', { class: 'mono', text: short(item.id, 26) }), el('td', { text: item.framework_id || '' }), el('td', { text: item.version || '' }), el('td', { text: item.scope || '' }), el('td', { text: item.scope_ref || '' }),
        el('td', {}, el('button', { class: 'btn small danger', onclick: () => guard(() => post('/api/installations/' + encodeURIComponent(item.id) + '/delete', {}), 'Установка снята').then(() => frameworks(box)), text: 'снять' })))));
      box.querySelector('.card .installations').replaceChildren(items.length ? el('table', { class: 'grid' }, el('thead', {}, el('tr', {}, ['id', 'фреймворк', 'версия', 'область', 'куда', ''].map((title) => el('th', { text: title })))), rows2) : el('div', { class: 'empty', text: 'установок нет' }));
    }, text: 'показать' })), el('div', { class: 'installations' }, el('div', { class: 'empty', text: 'нажмите «показать»' }))));
}

/** Сводка доверия одной строкой — для подтверждения активации. */
function summaryText(summary) {
  const parts = [];
  if ((summary.instruction_rules || 0) > 0) parts.push('инструкций: ' + summary.instruction_rules);
  if ((summary.permissions || []).length) parts.push('правил разрешений: ' + summary.permissions.length);
  if ((summary.commands || []).length) parts.push('команды: ' + summary.commands.join(', '));
  if ((summary.hooks || []).length) parts.push('хуки: ' + summary.hooks.length);
  if ((summary.mcp || []).length) parts.push('MCP-серверы: ' + summary.mcp.length);
  return parts.length ? parts.join('; ') + '.' : 'фреймворк ничего не запрашивает.';
}

function installDialog(row, box, sessions, projects) {
  const scope = selectOf([['session', 'в сессию'], ['project', 'в проект'], ['system', 'в систему']], 'session');
  const session = selectOf(sessions.map((item) => [item.id, (item.title || item.id) + ' · ' + short(item.id, 16)]));
  const project = selectOf(projects.map((item) => [item.id, item.name || item.path || item.id]));
  const refBox = el('span', {});
  const redraw = () => refBox.replaceChildren(scope.value === 'session' ? session : scope.value === 'project' ? project : el('span', { class: 'muted', text: 'для всех сессий' }));
  scope.addEventListener('change', redraw);
  redraw();
  const paramBox = el('div', {});
  let readParams = () => null; // пока манифест не прочитан — установка с значениями по умолчанию
  admin('framework', 'manifest', { framework_id: row.id }).then((manifest) => { readParams = fillParameters(paramBox, manifest); }).catch(() => null);
  const outcome = el('div', {}); // отказ ядра — здесь, в диалоге: какое поле не прошло и почему
  const box2 = el('div', { class: 'form' },
    field('Куда', el('div', { class: 'row' }, scope, refBox), 'Область установки: в одну сессию, в проект (для его сессий) или для всей системы.'),
    paramBox,
    el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: async () => {
      const scopeRef = scope.value === 'session' ? session.value : scope.value === 'project' ? project.value : '';
      if (scope.value !== 'system' && !scopeRef) return toast('Нужна сессия или проект — откройте диалог в папке проекта', 'warn');
      outcome.replaceChildren();
      try {
        await post('/api/frameworks/' + encodeURIComponent(row.id) + '/install', { scope: scope.value, scope_ref: scopeRef, params: readParams() });
      } catch (err) {
        outcome.replaceChildren(refusalNode(err));
        return undefined;
      }
      toast('Фреймворк установлен', 'ok');
      dialog.remove();
      await frameworks(box);
    }, text: 'установить' }), el('button', { class: 'btn', onclick: () => dialog.remove(), text: 'отмена' })),
    outcome);
  const dialog = el('div', { class: 'card' }, el('h3', { text: 'Установить «' + row.name + '»' }), box2);
  [...box.querySelectorAll(':scope > .card')].forEach((old) => old.remove());
  box.prepend(dialog);
  dialog.scrollIntoView({ block: 'nearest' });
}

/** Отказ ядра — заголовком и по строке на нарушение («count: значение 40 больше максимума 9»); без списка нарушений — как есть. */
function refusalNode(err) {
  const violations = err && err.details && Array.isArray(err.details.violations) ? err.details.violations : [];
  if (!violations.length) return errorNode(err);
  return el('div', { class: 'result bad' }, el('div', { text: err.message || String(err) }), el('ul', {}, violations.map((item) => el('li', { text: String((item.path || '').split('/').pop() || '') + ': ' + item.message }))));
}

/** Параметры установки (FR-FW-022): поля по описанию в манифесте, значения по умолчанию — из него же; пустое поле — «по умолчанию». */
function fillParameters(box, manifest) {
  const spec = (manifest && manifest.parameters) || {};
  box.replaceChildren(...Object.entries(spec).map(([name, parameter]) => {
    const kind = parameter.type || 'string';
    const options = (parameter.options || []).length ? selectOf(parameter.options.map((value) => [String(value), String(value)]), parameter.default === undefined || parameter.default === null ? '' : String(parameter.default)) : null;
    const input = options || (kind === 'boolean' ? el('input', { type: 'checkbox', checked: Boolean(parameter.default) })
      : kind === 'integer' || kind === 'number' ? el('input', { type: 'number', step: kind === 'integer' ? '1' : 'any', value: parameter.default === undefined || parameter.default === null ? '' : parameter.default })
        : el('input', { type: 'text', spellcheck: 'false', value: parameter.default === undefined || parameter.default === null ? '' : parameter.default }));
    input.dataset.parameter = name;
    input.dataset.kind = kind;
    const note = [parameter.description || '', parameter.required ? 'Обязательный.' : ''].filter(Boolean).join(' ');
    return kind === 'boolean' && !options ? field('', el('label', { class: 'check' }, input, name), note) : field(name, input, note);
  }));
  return () => Object.fromEntries([...box.querySelectorAll('[data-parameter]')].map((input) => [input.dataset.parameter, input.dataset.kind === 'boolean' ? input.checked : input.value.trim() === '' ? null : input.dataset.kind === 'integer' || input.dataset.kind === 'number' ? Number(input.value) : input.value.trim()]).filter(([, value]) => value !== null));
}

/** Создание фреймворка по форме (FR-FW-008, FR-UI-027): манифест собирается из полей, проверяется ядром и становится черновиком. */
function createFramework(box) {
  const spec = op('framework', 'create') || { args: [] };
  const id = el('input', { type: 'text', spellcheck: 'false', placeholder: 'my-framework' });
  const name = el('input', { type: 'text', placeholder: 'Название фреймворка' });
  let previous = ''; // что подставили в идентификатор в прошлый раз: ручную правку не затираем
  name.addEventListener('input', () => { if (!id.value || id.value === previous) { previous = slug(name.value); id.value = previous; } });
  const version = el('input', { type: 'text', spellcheck: 'false', value: '1.0.0' });
  const description = el('textarea', { rows: 2, placeholder: 'Зачем этот фреймворк: одна-две строки для себя' });
  const scopes = [['session', 'в сессию', true], ['project', 'в проект', true], ['system', 'в систему', false]].map(([value, title, checked]) => { const node = el('input', { type: 'checkbox', checked }); return [value, node]; });
  const instructions = el('textarea', { rows: 4, spellcheck: 'false', placeholder: 'Инструкции агенту — по одной на строку.\nНапример: отвечай кратко и по-русски' });
  const permissions = el('div', {});
  const addPermission = (values = {}) => {
    const effect = selectOf(EFFECTS.map(([value, title]) => [value, title]), values.effect || 'deny');
    const tools = el('input', { type: 'text', spellcheck: 'false', value: values.tools || '', placeholder: 'shell, fs_write' });
    const title = el('input', { type: 'text', value: values.title || '', placeholder: 'название правила' });
    const match = el('input', { type: 'text', spellcheck: 'false', value: values.match || '', placeholder: 'образцы аргументов через запятую: git push*' });
    const row = el('div', { class: 'rule-row' }, effect, tools, title, match, el('button', { class: 'btn small', title: 'Убрать правило', onclick: () => row.remove(), text: 'убрать' }));
    permissions.appendChild(row);
  };
  const agency = selectOf([['', 'не задан'], ...options('agency', spec.args.find((arg) => arg.name === 'agency'))]);
  const control = selectOf([['', 'не задан'], ...options('control', spec.args.find((arg) => arg.name === 'control'))]);
  const extra = el('textarea', { rows: 6, spellcheck: 'false', placeholder: '{"task_kinds": {…}, "roles": {…}, "procedures": {…}}' });
  const result = el('div', {});
  const manifest = () => {
    const rules = [...list(instructions.value).map((text) => ({ kind: 'instruction', text })), ...[...permissions.children].map((row) => {
      const [effect, tools, title, match] = row.children;
      return { kind: 'permission', effect: effect.value, ...(title.value.trim() ? { title: title.value.trim() } : {}), ...(list(tools.value).length ? { tools: list(tools.value) } : {}), ...(list(match.value).length ? { match: list(match.value) } : {}) };
    })];
    const data = { id: slug(id.value), name: name.value.trim(), version: version.value.trim() || '1.0.0', allowed_scopes: scopes.filter(([, node]) => node.checked).map(([value]) => value) };
    if (description.value.trim()) data.description = description.value.trim();
    if (rules.length) data.rules = rules;
    if (extra.value.trim()) Object.assign(data, JSON.parse(extra.value));
    return data;
  };
  const card = el('div', { class: 'card' },
    el('h3', { text: 'Новый фреймворк' }),
    el('p', { class: 'muted', text: 'Фреймворк — набор инструкций, прав и ограничений, который включается в сессию. Заполненный манифест проверяется ядром и становится черновиком; активировать его — отдельное решение, которое принимаете вы.' }),
    el('div', { class: 'grid2' }, field('Название *', name), field('Идентификатор *', id, 'Строчные латиница, цифры и дефисы; подставляется из названия.')),
    el('div', { class: 'grid2' }, field('Версия', version), field('Описание', description)),
    el('div', { class: 'field' }, el('label', { text: 'Где можно установить *' }), el('div', { class: 'row' }, scopes.map(([value, node]) => el('label', { class: 'check' }, node, value)))),
    field('Инструкции', instructions),
    el('div', { class: 'field' }, el('label', { text: 'Разрешения' }), permissions, el('button', { class: 'btn small', onclick: () => addPermission(), text: '+ правило разрешения' }), el('div', { class: 'hint', text: '«Запрещено» не перекрывается нижними областями; образцы — префикс команды или шаблон аргумента. Инструменты: shell, fs_read, fs_write, fs_edit, web_search, ask_user и другие из набора ядра.' })),
    el('div', { class: 'grid2' }, field('Пресет агентности', agency, 'Кто принимает решения в процедуре: код или модель.'), field('Пресет контроля', control, 'Проверка результата и строгость разрешений.')),
    details('Другие разделы манифеста (JSON)', field('Роли, типы задач, процедуры, хуки, лимиты', extra, 'Добавляется к манифесту как есть: для процедур и ролей удобнее «создать по описанию».')),
    el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: async () => {
      let data;
      try { data = manifest(); } catch (err) { return toast('Разделы JSON не разбираются: ' + err.message, 'warn'); }
      if (!data.id || !data.name) return toast('Заполните название и идентификатор', 'warn');
      if (!data.allowed_scopes.length) return toast('Отметьте хотя бы одну область установки', 'warn');
      const made = await guard(() => admin('framework', 'create', { manifest: data, agency: agency.value, control: control.value }));
      if (!made) return;
      if (made.framework) { await frameworks(box); detail(box, 'Черновик создан', createdNode(made)); } // черновик появился в таблице, итог — карточкой над ней
      else result.replaceChildren(createdNode(made)); // нарушения — под формой: поля заполнены, можно поправить
    }, text: 'Создать черновик' }), el('button', { class: 'btn', onclick: () => card.remove(), text: 'Отмена' })),
    result);
  [...box.querySelectorAll(':scope > .card')].forEach((old) => old.remove());
  box.prepend(card);
  card.scrollIntoView({ block: 'nearest' });
  name.focus();
}

/** Итог создания: нарушения — списком, черновик — с подсказкой о проверке и активации. ``byModel`` — черновик предложила модель. */
function createdNode(made, byModel = false) {
  const violations = made.violations || [];
  if (!made.framework) return el('div', { class: 'result bad' }, el('b', { text: byModel ? 'Модель предложила манифест с нарушениями — уточните описание и повторите:' : 'Манифест не прошёл проверку — исправьте форму:' }), el('ul', {}, violations.map((text) => el('li', { text }))));
  return el('div', { class: 'result ok' }, el('b', { text: 'Черновик «' + made.framework.name + '» создан и прошёл проверку. ' }), 'Он ещё не действует: посмотрите, что он просит, и активируйте.', violations.length ? el('ul', {}, violations.map((text) => el('li', { text }))) : null);
}

/** Черновик по описанию процесса: манифест предлагает модель, проверяет код (FR-FW-008). */
function synthesize(box) {
  const description = el('textarea', { rows: 5, placeholder: 'Опишите процесс: например, работаем через feature-ветки, тесты обязательны, слияние — только после одобрения человеком' });
  const result = el('div', {});
  const card = el('div', { class: 'card' }, el('h3', { text: 'Фреймворк по описанию' }),
    el('p', { class: 'muted', text: 'Модель составит черновик манифеста по вашему описанию. Ядро проверит его схему и ссылки; результат — черновик, без активации.' }),
    field('Описание процесса *', description),
    el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: async () => {
      if (!description.value.trim()) return toast('Опишите процесс', 'warn');
      const made = await guard(() => admin('framework', 'synthesize', { description: description.value.trim() }));
      if (!made) return;
      if (made.framework) { await frameworks(box); detail(box, 'Черновик создан', createdNode(made, true)); } // модель предложила манифест, ядро проверило
      else result.replaceChildren(createdNode(made, true));
    }, text: 'Составить черновик' }), el('button', { class: 'btn', onclick: () => card.remove(), text: 'Отмена' })), result);
  [...box.querySelectorAll(':scope > .card')].forEach((old) => old.remove());
  box.prepend(card);
  card.scrollIntoView({ block: 'nearest' });
  description.focus();
}

// --- MCP-серверы ----------------------------------------------------------------------------------------------------------
async function mcp(box) {
  const sessions = await get('/api/sessions?limit=30').catch(() => []);
  const pick = selectOf([['', 'серверы владельца'], ...sessions.map((item) => [item.id, 'сессия: ' + (item.title || item.id)])]);
  const out = el('div', {});
  const load = async () => {
    const session = sessions.find((item) => item.id === pick.value);
    const args = pick.value ? { session_id: pick.value, ...(session && session.cwd ? { cwd: session.cwd } : {}) } : {};
    let rows;
    try {
      rows = await admin('mcp', 'servers', args);
    } catch (err) { // папки сессии может не быть на машине ядра — тогда показываем серверы без уровня проекта
      rows = await admin('mcp', 'servers', pick.value ? { session_id: pick.value } : {}).catch(() => []);
    }
    out.replaceChildren(serverTable(rows, load));
  };
  pick.addEventListener('change', load);
  box.replaceChildren(
    el('p', { class: 'muted', text: 'Серверы владельца добавляются здесь и хранятся в конфигурации ядра; проект может добавить свои файлом .chebubryator3000/mcp.yaml (только в доверенной папке), фреймворк — разделом манифеста. Инструменты сервера агент получает в сессии как имя_сервера__инструмент; их вывод — недоверенные данные.' }),
    el('div', { class: 'row' }, pick, el('button', { class: 'btn small', onclick: load, text: 'обновить' }), opButton('mcp', 'tools', 'инструменты серверов сессии')),
    out);
  await load();
}

function serverTable(rows, reload) {
  const tableNode = rows.length ? el('table', { class: 'grid' }, el('thead', {}, el('tr', {}, ['сервер', 'источник', 'вход', 'состояние', 'действия'].map((title) => el('th', { text: title })))), el('tbody', {}, rows.map((row) => serverRow(row, reload)))) : el('div', { class: 'empty', text: 'MCP-серверов нет' });
  return el('div', {}, tableNode, mcpForm(reload));
}

function serverRow(row, reload) {
  const login = row.auth === 'oauth' ? (row.logged_in ? 'вход выполнен' : row.has_refresh ? 'ключ истёк, обновится при подключении' : 'вход не выполнен') : row.transport === 'http' ? 'ключ в заголовке' : 'локальный процесс';
  const state = row.connected ? 'подключён · инструментов: ' + row.tools.length : row.error || 'не подключался';
  return el('tr', {},
    el('td', {}, el('b', { text: row.name }), el('div', { class: 'muted mono', text: short(row.ref, 70) })),
    el('td', { text: SOURCES[row.source] || row.source }),
    el('td', { text: login }),
    el('td', { class: row.error ? 'mark bad' : row.connected ? 'mark ok' : 'muted', text: short(state, 160), title: row.error || '' }),
    el('td', {}, el('div', { class: 'row' },
      el('button', { class: 'btn small', onclick: () => guard(() => admin('mcp', 'test', { name: row.name }), null).then((checked) => checked && toast(checked.ok ? 'Подключён · инструментов: ' + checked.tools.length : short(checked.error, 200), checked.ok ? 'ok' : 'warn')), text: 'проверить' }),
      row.auth === 'oauth' ? el('button', { class: 'btn small', onclick: () => loginFlow(row, reload), text: row.logged_in ? 'войти заново' : 'войти' }) : null,
      row.auth === 'oauth' && (row.logged_in || row.has_refresh) ? opButton('mcp', 'logout', 'забыть вход', { name: row.name }, reload) : null,
      row.editable ? opButton('mcp', 'remove', 'убрать', { name: row.name }, reload) : null)));
}

/** Вход через браузер (FR-UI-026): страница входа открывается на машине ядра; кнопка ждёт согласия человека. */
async function loginFlow(row, reload) {
  toast('Открыт браузер для входа к «' + row.name + '». Подтвердите доступ на странице сервера', 'info');
  const result = await guard(() => admin('mcp', 'login', { name: row.name, browser: true }), null);
  if (result === null || result === undefined) return undefined;
  if (result.ok) { toast('Вход выполнен · инструментов: ' + result.tools.length, 'ok'); return reload(); }
  return toast(short(result.error || 'Вход не завершён', 220), 'warn');
}

/** Форма сервера: готовые наборы или своё описание; проверка подключается один раз и ничего не сохраняет. */
function mcpForm(reload) {
  const preset = selectOf(MCP_PRESETS.map(([value, title]) => [value, title]));
  const name = el('input', { type: 'text', spellcheck: 'false', placeholder: 'имя латиницей: notes' });
  const kind = selectOf([['http', 'по адресу (Streamable HTTP)'], ['stdio', 'локальная команда (stdio)']]);
  const url = el('input', { type: 'text', spellcheck: 'false', placeholder: 'https://…/mcp' });
  const command = el('input', { type: 'text', spellcheck: 'false', placeholder: 'npx, uvx, python…' });
  const args = el('textarea', { rows: 2, spellcheck: 'false', placeholder: 'аргументы — по одному в строке' });
  const headers = el('textarea', { rows: 2, spellcheck: 'false', placeholder: '{"Authorization": "Bearer ${ИМЯ_СЕКРЕТА}"}' });
  const env = el('textarea', { rows: 2, spellcheck: 'false', placeholder: '{"API_KEY": "ИМЯ_СЕКРЕТА"}' });
  const auth = selectOf([['', 'ключ в заголовке или без входа'], ['oauth', 'вход через браузер (OAuth)']]);
  const timeout = el('input', { type: 'number', min: '5', step: '5', placeholder: '60' });
  const note = el('div', { class: 'hint', text: MCP_PRESETS[0][3] || '' });
  const http = el('div', {}, field('Адрес *', url), field('Заголовки (JSON)', headers, 'Секреты не пишите сюда: запишите их в «Проекты и память → Секреты коннекторов» и сошлитесь как ${ИМЯ}.'), field('Вход', auth));
  const local = el('div', {}, field('Команда *', command), field('Аргументы', args), field('Переменные окружения (JSON)', env, 'Значение — имя секрета из хранилища; само значение в конфигурацию не попадает.'));
  const sync = () => { http.hidden = kind.value !== 'http'; local.hidden = kind.value !== 'stdio'; };
  kind.addEventListener('change', sync);
  sync();
  const fill = () => {
    const [id, , data, text] = MCP_PRESETS.find(([value]) => value === preset.value) || MCP_PRESETS[0];
    note.textContent = text || '';
    if (!data) return;
    name.value = data.name;
    kind.value = data.transport || (data.command ? 'stdio' : 'http');
    url.value = data.url || '';
    headers.value = data.headers ? JSON.stringify(data.headers, null, 1) : '';
    auth.value = data.auth || '';
    sync();
  };
  preset.addEventListener('change', fill);
  const read = () => {
    const data = { name: name.value.trim(), transport: kind.value };
    if (kind.value === 'http') data.url = url.value.trim();
    else { data.command = command.value.trim(); if (list(args.value).length) data.args = list(args.value); }
    if (kind.value === 'http' && headers.value.trim()) data.headers = JSON.parse(headers.value);
    if (kind.value === 'stdio' && env.value.trim()) data.env = JSON.parse(env.value);
    if (auth.value && kind.value === 'http') data.auth = auth.value;
    if (Number(timeout.value)) data.timeout_s = Number(timeout.value);
    return data;
  };
  const result = el('div', {});
  return section('Добавить сервер', el('div', { class: 'grid2' }, el('div', { class: 'field' }, el('label', { text: 'Готовый набор' }), preset, note), field('Имя *', name)),
    field('Подключение', kind), http, local, field('Таймаут, с', timeout, 'Пусто — 60. Первый запуск npx или uvx может скачивать пакет дольше — поставьте 180.'),
    el('div', { class: 'row' },
      el('button', { class: 'btn', onclick: async () => {
        let data;
        try { data = read(); } catch (err) { return toast('JSON не разбирается: ' + err.message, 'warn'); }
        let checked;
        try { checked = await admin('mcp', 'test', { server: data }); } catch (err) { checked = { ok: false, error: err.message || String(err) }; }
        result.replaceChildren(checked.ok ? probeNode(checked) : el('div', { class: 'result bad', text: checked.error || 'Сервер не ответил' }));
      }, text: 'Проверить подключение' }),
      el('button', { class: 'btn primary', onclick: async () => {
        let data;
        try { data = read(); } catch (err) { return toast('JSON не разбирается: ' + err.message, 'warn'); }
        if (!data.name) return toast('Задайте имя сервера', 'warn');
        // подключение даёт агенту новые инструменты: как и остальным изменениям состава, ему нужно согласие человека
        if (!(await confirmDialog('Подключить MCP-сервер «' + data.name + '»? Его инструменты станут доступны агенту в сессиях.', { ok: 'Подключить', danger: false }))) return;
        let added;
        try { added = await admin('mcp', 'add', { server: data }); } catch (err) { result.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) })); return undefined; }
        toast(added.connected ? 'Сервер добавлен и подключён · инструментов: ' + added.tools.length : 'Сервер добавлен, но не подключился: ' + short(added.error || '', 160), added.connected ? 'ok' : 'warn');
        return reload();
      }, text: 'Добавить' })),
    result);
}

/** Результат проверки: что даёт сервер и как помечены его инструменты. */
function probeNode(checked) {
  return el('div', { class: 'result ok' },
    el('b', { text: 'Подключён · ' + (checked.server && checked.server.name ? checked.server.name + ' · протокол ' + (checked.protocol || '') + ' · ' : '') + checked.duration_ms + ' мс' }),
    el('div', { class: 'muted', text: 'инструментов: ' + checked.tools.length + ' · ресурсов: ' + checked.resources.length + ' · промптов: ' + checked.prompts.length }),
    checked.tools.length ? el('ul', { class: 'tool-list' }, checked.tools.map((tool) => el('li', {}, el('span', { class: 'badge' + (tool.destructive ? ' warn' : tool.read_only ? ' ok' : ''), text: tool.destructive ? 'необратимо' : tool.read_only ? 'чтение' : 'спросит' }), el('b', { text: tool.name }), ' ' + tool.description))) : null);
}

// --- профили, навыки, расширения, хуки -------------------------------------------------------------------------------------
async function profiles(box) {
  const rows = await admin('profile', 'list').catch(() => []);
  const headRow = el('tr', {}, ['профиль', 'имя', 'описание', ''].map((title) => el('th', { text: title })));
  const body = el('tbody', {});
  rows.forEach((row) => {
    const name = row.id || row.name;
    const actions = el('div', { class: 'row' }, opButton('profile', 'get', 'показать', { name }), opButton('profile', 'remove', 'удалить', { name }, () => profiles(box)));
    body.appendChild(el('tr', {}, el('td', {}, el('b', { text: name })), el('td', { text: row.name || '' }), el('td', { text: row.description || '' }), el('td', {}, actions)));
  });
  box.replaceChildren(el('div', { class: 'row' }, opButton('profile', 'load', '+ зарегистрировать профиль из папки или файла')), rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'Профилей нет' }));
}

async function skills(box) {
  const data = await admin('skill', 'list');
  const list_ = (data && data.skills) || [];
  const problems = objectView({ duplicates: data.duplicates || [], problems: data.problems || [] });
  box.replaceChildren(section('Навыки (SKILL.md) владельца и проектов (' + list_.length + ')', list_.length ? table(list_) : el('div', { class: 'empty', text: 'Навыков нет' })), section('Дубликаты и проблемы', problems));
}

async function plugins(box) {
  const rows = await admin('plugin', 'list').catch(() => []);
  const headRow = el('tr', {}, ['расширение', 'версия', 'включено', 'описание', ''].map((title) => el('th', { text: title })));
  const body = el('tbody', {});
  rows.forEach((row) => {
    const name = row.id || row.name || '';
    const flip = el('button', { class: 'btn small', onclick: () => guard(() => admin('plugin', 'enable', { name, enabled: !row.enabled }), row.enabled ? 'Расширение выключено' : 'Расширение включено').then(() => plugins(box)), text: row.enabled ? 'выключить' : 'включить' });
    const actions = el('div', { class: 'row' }, flip, opButton('plugin', 'uninstall', 'удалить', { name }, () => plugins(box)));
    const mark = el('span', { class: 'mark ' + (row.enabled ? 'ok' : ''), text: row.enabled ? 'да' : 'нет' });
    body.appendChild(el('tr', {}, el('td', {}, el('b', { text: name })), el('td', { text: row.version || '' }), el('td', {}, mark), el('td', { text: row.description || '' }), el('td', {}, actions)));
  });
  const tools = el('div', { class: 'row' }, opButton('plugin', 'inspect', 'что внутри (до установки)'), opButton('plugin', 'install', '+ установить'), opButton('plugin', 'convert', 'конвертировать из другого харнесса'));
  box.replaceChildren(tools, rows.length ? el('table', { class: 'grid' }, el('thead', {}, headRow), body) : el('div', { class: 'empty', text: 'Расширений нет' }));
}

async function hooks(box) {
  const rows = await admin('hook', 'list', {}).catch(() => []);
  box.replaceChildren(el('p', { class: 'muted', text: 'Хуки владельца задаются в конфигурации (Правила → конфигурация), декларативные хуки фреймворков и проектные хуки — здесь. В недоверенной папке проектные хуки не действуют.' }),
    el('div', { class: 'row' }, opButton('hook', 'approve_project', 'подтвердить хуки проекта')),
    rows.length ? table(rows, undefined, (row) => detail(box, 'хук', objectView(row))) : el('div', { class: 'empty', text: 'Хуков нет' }));
}
