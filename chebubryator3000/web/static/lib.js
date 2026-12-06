// lib.js — общее для всех экранов chebubryator3000: доступ к ядру, построение DOM, формы по манифесту, маршруты,
// живой поток событий (FR-UI-014, FR-UI-018). Без библиотек и сборки (NFR-014).
// Текст от ядра вставляется только как текст (textContent): вывод модели, инструментов и файлов — недоверенные
// данные (FR-CTX-008). Разметку из строк здесь не собирает никто — это проверяет tests/test_ui_shell.py.

export const TOKEN_KEY = 'chebubryator3000.token';
export const NAME = 'chebubryator3000';
export const state = { token: '', session: null, run: null, view: 'chat', online: true, pending: 0, manifest: null, aliases: [], renderTicket: 0 };

// --- доступ к ядру --------------------------------------------------------------------------------------------------------
export class ApiError extends Error {
  constructor(message, extra = {}) {
    super(message);
    this.name = 'ApiError';
    this.code = extra.code || '';
    this.details = extra.details || {};
    this.status = extra.status || 0;
  }
}

export function readToken() {
  const match = location.search.match(/[?&]token=([^&]+)/);
  if (match) {
    state.token = decodeURIComponent(match[1]);
    try { localStorage.setItem(TOKEN_KEY, state.token); } catch (e) { /* режим без хранилища — ключ живёт только в адресе */ }
    history.replaceState(null, '', location.pathname + location.hash); // ключ не остаётся в адресной строке и истории
  } else {
    try { state.token = localStorage.getItem(TOKEN_KEY) || ''; } catch (e) { state.token = ''; }
  }
  return state.token;
}

export function setOnline(flag) {
  if (state.online === flag) return;
  state.online = flag;
  emit('core', { kind: flag ? 'online' : 'offline' });
}

export async function api(method, path, body) {
  let res;
  try {
    res = await fetch(path, { method, headers: { Authorization: 'Bearer ' + state.token, 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (e) {
    setOnline(false);
    throw new ApiError('Ядро не отвечает: оно остановлено или перезапускается', { code: 'core.offline' });
  }
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) throw new ApiError('Нужен ключ доступа — откройте интерфейс командой chebubryator3000 web', { code: 'auth.required', status: 401 });
  if (!res.ok) {
    const error = data.error || {};
    throw new ApiError(error.message || 'Ошибка ' + res.status, { code: error.code, details: error.details, status: res.status });
  }
  setOnline(true);
  return data;
}

export const get = (path) => api('GET', path);
export const post = (path, body = {}) => api('POST', path, body);
export const admin = (domain, operation, args = {}) => api('POST', '/api/admin/' + encodeURIComponent(domain) + '/' + encodeURIComponent(operation), args);
export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// --- DOM: только текст ----------------------------------------------------------------------------------------------------
export function el(tag, props, ...children) {
  const node = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'html' || key === 'innerhtml') throw new Error('el(): разметка из строк запрещена — только текст');
      if (key === 'class' || key === 'className') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key === 'dataset') Object.assign(node.dataset, value);
      else if (key === 'style' && typeof value === 'object') Object.assign(node.style, value);
      else if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2).toLowerCase(), value);
      else if (key === 'for') node.htmlFor = value;
      else if (key === 'disabled' || key === 'checked' || key === 'required' || key === 'hidden' || key === 'selected' || key === 'open' || key === 'autofocus') node[key] = Boolean(value);
      else if (key === 'value') node.value = value;
      else node.setAttribute(key, value);
    }
  }
  for (const child of children.flat(Infinity)) {
    if (child === undefined || child === null || child === false) continue;
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

let toastTimer = null;
export function toast(text, kind = 'info') {
  const node = document.getElementById('toast');
  if (!node) return;
  node.textContent = text;
  node.className = 'toast ' + kind;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, kind === 'warn' ? 9000 : 4500);
}

export function errorNode(err) {
  const wrap = el('div', { class: 'result bad' });
  wrap.appendChild(el('div', { text: err && err.message ? err.message : String(err) }));
  const details = err && err.details && typeof err.details === 'object' ? err.details : {};
  const extra = Object.entries(details).filter(([key, value]) => !(Array.isArray(value) && key === 'log'));
  if (extra.length) wrap.appendChild(el('div', { class: 'muted', text: extra.map(([key, value]) => key + ': ' + (typeof value === 'object' ? JSON.stringify(value) : String(value))).slice(0, 6).join(' · ') }));
  if (Array.isArray(details.log) && details.log.length) wrap.appendChild(el('pre', { class: 'json', text: details.log.slice(-30).join('\n') }));
  return wrap;
}

export async function guard(fn, okText = '') {
  try {
    const value = await fn();
    if (okText) toast(okText, 'ok');
    return value;
  } catch (err) {
    toast(err.message || String(err), 'warn');
    return undefined;
  }
}

// --- форматирование -------------------------------------------------------------------------------------------------------
export const fmt = (n) => Number(n || 0).toLocaleString('ru-RU');
export const money = (v) => Number(v || 0).toFixed(4);
/** Текст результата инструмента без обёртки недоверенных данных (I-08): источник показывается пометкой, а не тегом. */
export function plain(value) {
  const text = String(value ?? '');
  const match = /^<untrusted-content source="([^"]*)">\n?([\s\S]*?)\n?<\/untrusted-content>$/.exec(text);
  return match ? { text: match[2], source: match[1] } : { text, source: '' };
}

export const short = (value, limit = 90) => {
  const text = String(value === undefined || value === null ? '' : value);
  return text.length <= limit ? text : text.slice(0, limit - 1) + '…';
};
export function when(value) {
  if (value === undefined || value === null || value === '') return '';
  const numeric = typeof value === 'number' || /^\d+(\.\d+)?$/.test(String(value));
  const date = numeric ? new Date(Number(value) * 1000) : new Date(value);
  if (isNaN(date.getTime())) return String(value);
  return date.toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
}
export function day(value) {
  const date = new Date(typeof value === 'number' ? value * 1000 : value);
  return isNaN(date.getTime()) ? String(value) : date.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit', year: 'numeric' });
}
const TIME_KEYS = /(_at|^ts$|^time$|_time$|^next_run$|^last_run$|_run$|^start$|^end$|^deadline$|^created$|^updated$)/;

export function cell(value, key = '') {
  if (value === undefined || value === null || value === '') return el('span', { class: 'muted', text: '—' });
  if (typeof value === 'boolean') return el('span', { class: 'mark ' + (value ? 'ok' : ''), text: value ? 'да' : 'нет' });
  if (typeof value === 'number' || typeof value === 'string') {
    if (TIME_KEYS.test(key)) return el('span', { text: when(value), title: String(value) });
    if (/_ms$/.test(key) && typeof value === 'number') return el('span', { text: Math.round(value) + ' мс' });
    if (/_seconds$|^seconds$/.test(key) && typeof value === 'number') return el('span', { text: fmt(value) + ' с' });
    if (key === 'cost' && typeof value === 'number') return el('span', { text: money(value) });
    return el('span', { class: typeof value === 'number' ? 'mono' : '', text: String(value) });
  }
  if (Array.isArray(value)) {
    if (!value.length) return el('span', { class: 'muted', text: '—' });
    if (value.every((item) => item === null || typeof item !== 'object')) return el('span', { class: 'mono', text: value.map((item) => String(item)).join(', ') });
    return el('span', { class: 'muted', text: value.length + ' …' });
  }
  if (typeof value === 'object') return details(Object.keys(value).length + ' полей', jsonBlock(value));
  return el('span', { text: String(value) });
}

const PRIORITY = ['id', 'title', 'name', 'status', 'kind', 'scope', 'effect', 'tools', 'decider', 'point', 'level', 'ok', 'version', 'enabled', 'cron', 'next_run', 'next_text', 'text', 'question', 'actor', 'object', 'action', 'ts', 'created_at', 'updated_at', 'detail', 'model', 'cost', 'tokens', 'duration_ms'];
const HIDE = new Set(['meta', 'payload', 'history', 'actor_id', 'actor_kind', 'trace_id', 'principal_id', 'principal_kind']);

export function inferColumns(rows) {
  const keys = [];
  for (const row of rows.slice(0, 40)) for (const key of Object.keys(row)) if (!keys.includes(key) && !HIDE.has(key)) keys.push(key);
  return keys.sort((a, b) => (PRIORITY.indexOf(a) + 1 || 99) - (PRIORITY.indexOf(b) + 1 || 99)).slice(0, 12).map((key) => [key, '']);
}

export function table(rows, columns, onPick) {
  if (!Array.isArray(rows) || !rows.length) return el('div', { class: 'empty', text: 'пусто' });
  const list = rows.filter((row) => row && typeof row === 'object' && !Array.isArray(row));
  if (!list.length) return el('pre', { class: 'pre', text: rows.map(String).join('\n') });
  const cols = columns || inferColumns(list);
  const body = el('tbody', {});
  list.forEach((row, index) => {
    const tr = el('tr', {}, cols.map(([key, title]) => el('td', {}, cell(row[key], key))));
    if (onPick) {
      tr.classList.add('click');
      tr.addEventListener('click', () => onPick(row, index));
    }
    body.appendChild(tr);
  });
  return el('table', { class: 'grid' }, el('thead', {}, el('tr', {}, cols.map(([key, title]) => el('th', { text: title || key })))), body);
}

export const kv = (pairs) => el('dl', { class: 'kv' }, pairs.filter(([, value]) => value !== undefined).flatMap(([key, value]) => [el('dt', { text: key }), el('dd', {}, value instanceof Node ? value : cell(value, key))]));

export function jsonBlock(value) {
  let text;
  try { text = typeof value === 'string' ? value : JSON.stringify(value, null, 1); } catch (e) { text = String(value); }
  return el('pre', { class: 'json', text });
}

export function details(title, node) {
  return el('details', {}, el('summary', { text: title }), node);
}

export function objectView(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return renderResult(value); // строка, число, список — не объект с полями
  const scalars = [], nested = [];
  for (const [key, item] of Object.entries(value || {})) (item !== null && typeof item === 'object' ? nested : scalars).push([key, item]);
  const node = el('div', {});
  if (scalars.length) node.appendChild(kv(scalars));
  for (const [key, item] of nested) node.appendChild(Array.isArray(item) ? details(key + ' (' + item.length + ')', renderResult(item)) : details(key, objectView(item)));
  return node.children.length ? node : el('div', { class: 'empty', text: 'пусто' });
}

// --- результат операции ---------------------------------------------------------------------------------------------------
export function renderResult(value, view = '') {
  if (view === 'text' || view === 'stdout') {
    const text = view === 'stdout' && value && typeof value === 'object' ? [value.stdout || '', value.stderr || '', '— код ' + value.exit_code + (value.timed_out ? ' · таймаут' : '')].filter((part) => part !== '').join('\n') : (Array.isArray(value) ? value.join('\n') : String(value ?? ''));
    return el('pre', { class: 'pre', text: text || 'пусто' }); // пустой результат — «пусто», а не пустой блок
  }
  if (view === 'doctor') return doctorView(value);
  if (view === 'report') return value && typeof value === 'object' && Array.isArray(value.rows) ? reportView(value) : (value && typeof value.text === 'string' ? el('pre', { class: 'pre', text: value.text }) : jsonBlock(value));
  if (view === 'steps' && value && typeof value === 'object') return el('div', {}, el('div', { class: 'result ' + (value.ok ? 'ok' : 'bad'), text: value.message || (value.ok ? 'готово' : 'не готово') }), el('div', {}, (value.steps || []).map((step) => el('div', { class: 'item' }, el('span', { class: 'mark ' + (step.ok ? 'ok' : 'bad'), text: step.ok ? '✓ ' : '✗ ' }), el('b', { text: step.stage || '' }), ' ' + short(step.output || '', 220)))));
  if (view === 'mast' && value && typeof value === 'object') return el('div', {}, el('div', { text: (value.framework || '') + ': рисков — ' + value.risks }), (value.procedures || []).map((proc) => el('details', {}, el('summary', { text: proc.procedure + (proc.team ? ' (командная)' : ' (одиночная)') + ' — рисков ' + proc.risks }), el('div', {}, (proc.modes || []).filter((mode) => mode.status !== 'na').map((mode) => el('div', { class: 'item' }, el('span', { class: 'mark ' + (mode.status === 'risk' ? 'bad' : 'ok'), text: mode.status === 'risk' ? '✗ ' : '✓ ' }), '[' + mode.category + '] ' + mode.mode + ': ' + mode.detail))))));
  if (view === 'events') return Array.isArray(value) && value.length ? table(value, [['start', 'когда'], ['title', 'название'], ['calendar', 'календарь']]) : el('div', { class: 'empty', text: 'событий нет' });
  if (view === 'list') return Array.isArray(value) && value.every((item) => typeof item !== 'object') ? el('pre', { class: 'pre', text: value.join('\n') || 'нарушений нет' }) : renderResult(value);
  if (value === undefined || value === null || value === '') return el('div', { class: 'empty', text: 'пусто' });
  if (typeof value === 'string') return el('pre', { class: 'pre', text: value });
  if (typeof value === 'number' || typeof value === 'boolean') return el('div', { text: String(value) });
  if (Array.isArray(value)) return table(value);
  if (typeof value.text === 'string') return el('div', {}, el('pre', { class: 'pre', text: value.text }), Object.keys(value).length > 1 ? details('остальное', objectView(Object.fromEntries(Object.entries(value).filter(([key]) => key !== 'text')))) : null);
  return objectView(value);
}

export function doctorView(report) {
  const marks = { error: '✗', warn: '!', info: '·' };
  return el('div', {}, el('div', { class: 'result ' + (report.ok ? 'ok' : 'bad'), text: report.ok ? 'всё в порядке' : (report.errors || []).length ? 'есть ошибки: ' + (report.errors || []).join(', ') : 'есть замечания: ' + (report.warnings || []).join(', ') }),
    el('div', { class: 'checks' }, (report.checks || []).map((check) => el('div', { class: 'checkrow' },
      el('span', { class: 'mark ' + (check.ok ? 'ok' : check.level === 'warn' ? 'warn' : 'bad'), text: check.ok ? '✓' : marks[check.level] || '✗' }),
      el('b', { text: check.name }), el('span', { text: check.detail }), check.hint && !check.ok ? el('span', { class: 'hint', text: '→ ' + check.hint }) : null))));
}

export function reportView(report) {
  const passed = report.passed !== undefined ? report.passed + ' из ' + report.total + ' · ' : '';
  const verdict = el('div', { class: 'result ' + (report.ok ? 'ok' : 'bad'), text: passed + (report.ok ? 'все реплики совпали, уровень L0' : 'есть расхождения') });
  const headRow = el('tr', {}, ['✓', 'реплика', 'ответ ядра', 'ожидалось'].map((title) => el('th', { text: title })));
  const rows = (report.rows || []).map((row) => {
    const mark = el('td', {}, el('span', { class: 'mark ' + (row.ok ? 'ok' : 'bad'), text: row.ok ? '✓' : '✗' }));
    const input = el('td', { text: row.input || '(пусто)' });
    const actual = el('td', { text: row.actual || '' });
    const expected = el('td', { class: 'muted', text: row.ok ? '' : row.expected || '' });
    return el('tr', {}, mark, input, actual, expected);
  });
  return el('div', {}, verdict, el('table', { class: 'grid' }, el('thead', {}, headRow), el('tbody', {}, rows)));
}

// --- формы по манифесту ----------------------------------------------------------------------------------------------------
function makeInput(arg, value) {
  const type = arg.type || 'str';
  if (type === 'bool') return el('input', { type: 'checkbox', checked: Boolean(value !== undefined ? value : arg.default) });
  if (type === 'select') {
    const select = el('select', {}, arg.required || arg.default !== undefined ? null : el('option', { value: '', text: '— не задано —' }), (arg.options || []).map((option) => el('option', { value: option.value, text: option.title || option.value })));
    select.value = String(value !== undefined ? value : arg.default !== undefined ? arg.default : '');
    return select;
  }
  if (type === 'json') return el('textarea', { rows: 3, spellcheck: 'false', placeholder: arg.required ? '{…}' : 'пусто — не передавать' }, value !== undefined ? (typeof value === 'string' ? value : JSON.stringify(value)) : '');
  if (type === 'text') return el('textarea', { rows: 4 }, value !== undefined ? value : '');
  if (type === 'int' || type === 'float') return el('input', { type: 'number', step: type === 'int' ? '1' : 'any', value: value !== undefined ? value : arg.default !== undefined ? arg.default : '' });
  if (type === 'secret') return el('input', { type: 'password', autocomplete: 'off', value: value !== undefined ? value : '' });
  if (type === 'list') return el('textarea', { rows: 2, spellcheck: 'false', placeholder: 'через запятую или по одному в строке' });
  return el('input', { type: 'text', spellcheck: 'false', value: value !== undefined ? value : arg.default !== undefined ? arg.default : '' });
}

export function field(arg, value) {
  const input = makeInput(arg, value);
  input.dataset.arg = arg.name;
  const wrap = el('div', { class: 'field' }, el('label', { text: arg.label + (arg.required ? ' *' : '') }), input);
  if (arg.hint) wrap.appendChild(el('div', { class: 'hint', text: arg.hint }));
  if (arg.type === 'bool') wrap.classList.add('check');
  return wrap;
}

export function buildForm(args, values = {}) {
  const node = el('div', { class: 'form' }, (args || []).map((arg) => field(arg, values[arg.name])));
  const read = () => {
    const out = {}, errors = [];
    for (const arg of args || []) {
      const input = node.querySelector('[data-arg="' + arg.name + '"]');
      if (!input) continue;
      const raw = input.value;
      const type = arg.type || 'str';
      if (type === 'bool') { out[arg.name] = input.checked; continue; }
      if (type === 'int' || type === 'float') {
        if (raw.trim() === '') continue;
        const number = Number(raw);
        if (!isFinite(number) || (type === 'int' && !Number.isInteger(number))) { errors.push(arg.label + ': нужно ' + (type === 'int' ? 'целое' : 'число')); continue; }
        out[arg.name] = number;
        continue;
      }
      if (type === 'json') {
        if (raw.trim() === '') continue;
        try { out[arg.name] = JSON.parse(raw); } catch (e) { errors.push(arg.label + ': не JSON — ' + e.message); }
        continue;
      }
      if (type === 'list') {
        const items = raw.split(/[\n,]/).map((item) => item.trim()).filter(Boolean);
        if (items.length) out[arg.name] = items;
        continue;
      }
      const text = raw.trim();
      if (text) out[arg.name] = text;
      if (!text && arg.required) errors.push('Заполните: ' + arg.label);
    }
    return { values: out, errors };
  };
  return { node, read };
}

export function simpleForm(fields, submit, { submitText = 'Выполнить', values = {} } = {}) {
  // fields: [имя, подпись, тип?, подсказка?, варианты?] — небольшая форма без манифеста; варианты — [[значение, название]]
  const args = fields.map(([name, label, type = 'str', hint = '', options]) => ({ name, label, type, hint, options: (options || []).map(([value, title]) => ({ value, title })) }));
  const built = buildForm(args, values);
  const button = el('button', { class: 'btn primary', onclick: async () => {
    const { values: out, errors } = built.read();
    if (errors.length) return toast(errors.join('; '), 'warn');
    button.disabled = true;
    try { await submit(out); } catch (err) { toast(err.message || String(err), 'warn'); } finally { button.disabled = false; }
  } }, submitText);
  return el('form', { class: 'form', onsubmit: (e) => e.preventDefault() }, built.node, el('div', { class: 'row' }, button));
}

export async function confirmDialog(text, { title = 'Подтвердите действие', ok = 'Продолжить', danger = true } = {}) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (flag) => { if (!settled) { settled = true; resolve(flag); } };
    const box = el('div', { class: 'modal' }, el('div', { class: 'box' }, el('h2', { text: title }), el('p', { text }),
      el('div', { class: 'row right' }, el('button', { class: 'btn', onclick: () => { box.remove(); done(false); } }, 'Отмена'), el('button', { class: 'btn ' + (danger ? 'danger' : 'primary'), onclick: () => { box.remove(); done(true); } }, ok))));
    box.addEventListener('click', (e) => { if (e.target === box) { box.remove(); done(false); } });
    box.close = () => { box.remove(); done(false); }; // смена экрана закрывает окно как «Отмена»
    document.body.appendChild(box);
    box.querySelector('.btn.' + (danger ? 'danger' : 'primary')).focus();
  });
}

export function modal({ title, body, actions, wide = false, on_close = null }) {
  const box = el('div', { class: 'box' }, el('h2', { text: title }), body, actions ? el('div', { class: 'row right', style: { marginTop: '14px' } }, actions) : null);
  const node = el('div', { class: 'modal' + (wide ? ' wide' : '') }, box);
  const close = () => { node.remove(); document.removeEventListener('keydown', onKey); if (on_close) on_close(); };
  const onKey = (e) => { if (e.key === 'Escape') close(); };
  node.close = close;
  document.addEventListener('keydown', onKey);
  node.addEventListener('click', (e) => { if (e.target === node) close(); });
  document.body.appendChild(node);
  return { node, box, close };
}

export function restartHint() {
  return el('div', { class: 'result', text: 'Изменение записано. Новую конфигурацию возьмёт перезапущенное ядро: Настройки → Ядро → «Перезапустить ядро».' });
}

/** Значения операции без формы: заданные и умолчания из описания. */
function withDefaults(spec, preset) {
  const values = { ...preset };
  for (const arg of spec.args || []) if (values[arg.name] === undefined && arg.default !== undefined && arg.default !== '') values[arg.name] = arg.default;
  return values;
}

/** Вопрос перед опасной операцией с известными значениями: к общему тексту добавляется, над чем именно она выполняется. */
function confirmText(spec, values) {
  const target = ['name', 'framework_id', 'rule_id', 'job_id', 'record_id', 'item_id', 'session_id', 'event_id', 'id', 'key', 'point', 'source', 'path'].map((key) => (values[key] === undefined || values[key] === '' ? '' : String(values[key]))).filter(Boolean);
  return (spec.confirm || 'Выполнить?') + (target.length ? ' Объект: ' + target.join(', ') + '.' : '');
}

/** Действие строки таблицы: все значения известны, результат забирает кнопка — подтверждение (для опасных), выполнение,
 * сообщение; окно открывается только с ошибкой. */
async function runBrief(domain, spec, values) {
  if (spec.danger && !(await confirmDialog(confirmText(spec, values)))) return null;
  try {
    const value = await admin(domain, spec.name, values);
    toast(spec.danger ? 'Выполнено: ' + spec.title : 'Готово: ' + spec.title, 'ok');
    return value;
  } catch (err) {
    const view = modal({ title: spec.title, body: errorNode(err), wide: true });
    view.box.appendChild(el('div', { class: 'row right', style: { marginTop: '14px' } }, el('button', { class: 'btn', onclick: view.close }, 'Закрыть')));
    return null;
  }
}

/** Окно операции: форма с предзаполненными значениями, результат и кнопка повтора; ``confirmed`` — первое выполнение уже
 * одобрено, повтор с другими значениями спрашивает заново. */
function operationWindow(domain, spec, values, auto, confirmed = false) {
  const built = buildForm(spec.args, values);
  const out = el('div', {});
  return new Promise((resolve) => {
    const footer = el('div', { class: 'row' });
    const view = modal({ title: spec.title, body: el('div', {}, built.node, out), actions: footer, wide: true, on_close: () => resolve(null) });
    const run = async (button) => {
      const { values: entered, errors } = built.read();
      if (errors.length) return toast(errors.join('; '), 'warn');
      const allowed = confirmed;
      confirmed = false;
      if (!allowed && spec.danger && !(await confirmDialog(spec.confirm || 'Выполнить?'))) return;
      button.disabled = true;
      out.replaceChildren(el('div', { class: 'muted', text: 'Выполняется…' }));
      try {
        const value = await admin(domain, spec.name, entered);
        out.replaceChildren(...[renderResult(value, spec.view), spec.restart ? restartHint() : null].filter(Boolean)); // replaceChildren превращает null в текст «null»
        toast(spec.danger ? 'Выполнено: ' + spec.title : 'Готово: ' + spec.title, 'ok');
        resolve(value);
        return value;
      } catch (err) {
        out.replaceChildren(errorNode(err));
        return null;
      } finally { button.disabled = false; }
    };
    footer.append(
      el('button', { class: 'btn', onclick: () => { view.close(); resolve(null); } }, 'Закрыть'),
      el('button', { class: 'btn ' + (spec.danger ? 'danger' : 'primary'), onclick: (e) => run(e.currentTarget) }, 'Выполнить'),
    );
    if (auto) run(footer.lastChild);
  });
}

/** Выполнить операцию ядра по её описанию из манифеста: форма → результат (FR-UI-018). Без полей операция выполняется сразу —
 * форма с одной кнопкой ничего не спрашивает. Когда все обязательные значения известны, опасная операция сначала спрашивает
 * подтверждение и только потом открывает окно с результатом; с ``brief`` окно не открывается вовсе. */
export function runOperation(domain, spec, preset = {}, { brief = false } = {}) {
  const known = !(spec.args || []).some((arg) => arg.required && !String(preset[arg.name] ?? '').trim());
  const values = withDefaults(spec, preset);
  if (known && brief) return runBrief(domain, spec, values);
  if (known && spec.danger) return confirmDialog(confirmText(spec, values)).then((yes) => (yes ? operationWindow(domain, spec, values, true, true) : null));
  return operationWindow(domain, spec, values, known);
}

export function op(domain, name) {
  for (const group of state.manifest || []) for (const item of group.domains) if (item.id === domain) return item.operations.find((operation) => operation.name === name);
  return undefined;
}

export function runOp(domain, name, preset, options) {
  const spec = op(domain, name);
  if (!spec) return Promise.reject(new Error('В манифесте нет операции ' + domain + '.' + name));
  return runOperation(domain, spec, preset, options);
}

/** Кнопка «операция ядра по манифесту»: форма и подтверждение — общие (FR-UI-018). ``preset`` — значения формы или функция, которая их считает в момент клика.
 * С ``after`` кнопка сама распоряжается результатом, и операция с известными значениями идёт без окна. */
export function opButton(domain, name, label, preset, after = null) {
  const spec = op(domain, name);
  return el('button', { class: 'btn' + (spec && spec.danger ? ' danger' : ''), title: spec ? spec.title : domain + '.' + name, onclick: async () => {
    const value = await runOp(domain, name, typeof preset === 'function' ? preset() : preset, { brief: Boolean(after) });
    if (value !== null && value !== undefined && after) after(value);
  } }, label || (spec && spec.title) || name);
}

/** Экран ещё текущий (его рисуют в последний раз) и либо ещё вставляется, либо уже на странице. */
export function shown(ticket, node, mounted) {
  return ticket === state.renderTicket && (!mounted || document.body.contains(node));
}

/** Карточка раздела с заголовком и содержимым. */
export function section(title, ...nodes) {
  return el('div', { class: 'card' }, el('div', { class: 'view-head' }, el('h3', { text: title }), el('span', { class: 'grow' })), ...nodes);
}

/** Ряд кнопок-операций: ``[[домен, операция, подпись?], …]`` с общими предзаполненными значениями. */
export function opToolbar(items, preset = {}, after = null) {
  const base = typeof preset === 'function' ? preset : { ...preset };
  return el('div', { class: 'row' }, items.map(([domain, name, label]) => opButton(domain, name, label, base, after)));
}

// --- маршруты и навигация -------------------------------------------------------------------------------------------------
const views = new Map();
let renderTicket = 0;

export function register(def) {
  views.set(def.id, def);
  return def;
}

export function navigate(id, params) {
  const query = params && Object.keys(params).length ? '?' + new URLSearchParams(params).toString() : '';
  if (location.hash === '#/' + id + query) renderRoute();
  else location.hash = '#/' + id + query;
}

export function routeParams() {
  const hash = location.hash.replace(/^#\/?/, '');
  const index = hash.indexOf('?');
  return new URLSearchParams(index >= 0 ? hash.slice(index + 1) : '');
}

export async function renderRoute() {
  const id = location.hash.replace(/^#\/?/, '').split('?')[0] || 'chat';
  const view = views.get(id) || views.get('chat');
  const main = document.getElementById('view');
  const ticket = ++renderTicket;
  state.view = view.id;
  state.renderTicket = ticket; // экран сверяет с ним свой билет: рисует только пока он текущий
  document.querySelectorAll('#nav a').forEach((a) => a.classList.toggle('active', a.dataset.view === view.id));
  main.replaceChildren(el('div', { class: 'boot', text: 'Загрузка…' }));
  emit('leave', view.id);
  let node;
  try {
    node = await view.render(routeParams());
  } catch (err) {
    node = el('section', { class: 'wrap' }, errorNode(err));
  }
  if (ticket === renderTicket) main.replaceChildren(node);
}

export function buildNav() {
  const nav = document.getElementById('nav');
  if (!nav) return;
  const groups = new Map();
  for (const def of [...views.values()].sort((a, b) => (a.order || 0) - (b.order || 0))) {
    const name = def.group || '';
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(def);
  }
  nav.replaceChildren(...[...groups.entries()].flatMap(([name, defs]) => [
    ...(name ? [el('div', { class: 'group', text: name })] : []),
    ...defs.map((def) => el('a', { dataset: { view: def.id }, title: def.title, onclick: (e) => { e.preventDefault(); navigate(def.id); }, text: def.title })),
  ]));
}

export function head(title, ...tools) {
  return el('div', { class: 'view-head' }, el('h2', { text: title }), el('span', { class: 'spacer' }), ...tools);
}

export function tabs(items, active, onPick) {
  return el('div', { class: 'tabs' }, items.map(([id, title]) => el('button', { class: 'tab' + (id === active ? ' active' : ''), onclick: () => onPick(id), text: title })));
}

export function download(name, value) {
  const blob = new Blob([typeof value === 'string' ? value : JSON.stringify(value, null, 1)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const link = el('a', { href: url, download: name });
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

// --- события --------------------------------------------------------------------------------------------------------------
const handlers = new Map();

export function on(type, fn) {
  if (!handlers.has(type)) handlers.set(type, new Set());
  handlers.get(type).add(fn);
  return () => handlers.get(type).delete(fn);
}

export function emit(type, payload = {}, event = null) {
  for (const fn of [...(handlers.get(type) || []), ...(handlers.get('*') || [])]) {
    try { fn(payload, event); } catch (e) { console.error(e); }
  }
}

/** Смена экрана закрывает открытые окна: форма или подтверждение не должно висеть над другим разделом. */
on('leave', () => [...document.querySelectorAll('.modal')].forEach((node) => { if (node.close) node.close(); else node.remove(); }));

/** Живая лента ядра (SSE): переподключается сама; после обрыва оповещает экраны, чтобы перечитали состояние. Когда ядро
 * закрывает ленту само (останавливается или перезапускается по кнопке — FR-UI-020), страница ждёт и подключается снова. */
export async function live() {
  while (true) {
    let stopped = false;
    try {
      const res = await fetch('/api/events', { headers: { Authorization: 'Bearer ' + state.token } });
      if (!res.ok) throw new Error('events ' + res.status);
      setOnline(true);
      const reader = res.body.getReader(), decoder = new TextDecoder();
      let buffer = '';
      read: while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let index;
        while ((index = buffer.indexOf('\n\n')) >= 0) {
          const frame = buffer.slice(0, index);
          buffer = buffer.slice(index + 2);
          const line = frame.split('\n').find((part) => part.startsWith('data: '));
          if (!line) continue;
          let event;
          try { event = JSON.parse(line.slice(6)); } catch (e) { continue; }
          if (event.type === 'eof' || event.type === 'ping') continue;
          if (event.type === 'closing') { stopped = true; break read; }
          emit(event.type, event.payload || {}, event);
        }
      }
      reader.cancel().catch(() => undefined);
    } catch (e) { /* обрыв связи — переподключение ниже */ }
    setOnline(false);
    await sleep(stopped ? 1000 : 2000);
    emit('reconnect');
  }
}

let probing = false;
let queued = false;
export async function pollStatus() {
  if (probing) { queued = true; return null; } // опрос идёт — по его концу сразу ещё один, чтобы не остаться на устаревшем состоянии
  probing = true;
  try {
    let status = null;
    do {
      queued = false;
      try {
        status = await get('/api/status');
        setOnline(true);
      } catch (err) {
        status = null;
        setOnline(false);
      }
      drawStatus(status);
    } while (queued);
    return status;
  } finally { probing = false; }
}

export function drawStatus(status) {
  const node = document.getElementById('status');
  if (!node) return;
  if (!status) { node.replaceChildren(el('span', {}, el('span', { class: 'dot' }), 'ядро не отвечает')); return; }
  state.pending = status.pending || 0;
  const ready = status.gateway && status.gateway.ok; // null — ядро ещё проверяет шлюз
  const box = status.sandbox || {};
  const sandboxText = box.sandbox_available ? (box.runtime || box.sandbox_level) : box.sandbox_available === null ? 'проверяется' : 'недоступна';
  node.replaceChildren(...[
    el('span', { title: (status.gateway || {}).url || '' }, el('span', { class: 'dot' + (ready ? ' ok' : '') }), 'модель ' + (ready ? 'готова' : ready === null ? 'проверяется' : 'не готова')),
    el('span', { title: box.detail || '', onclick: () => { location.hash = '#/settings'; } }, 'песочница: ' + sandboxText),
  ].filter(Boolean));
  const ver = document.getElementById('ver');
  if (ver) ver.textContent = 'v' + status.version;
  const button = document.getElementById('pending-btn');
  if (button) { button.hidden = !status.pending; button.textContent = status.pending + ' ждут ответа'; button.classList.toggle('warn', Boolean(status.pending)); button.onclick = () => navigate('inbox'); }
}

export function banner(text, kind = 'warn', actions = []) {
  const node = document.getElementById('banner');
  if (!node) return;
  if (!text) { node.hidden = true; node.replaceChildren(); return; }
  node.hidden = false;
  node.className = 'banner ' + kind;
  node.replaceChildren(el('span', { text }), ...actions);
}
