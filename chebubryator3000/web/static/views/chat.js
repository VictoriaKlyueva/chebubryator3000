// Диалог (FR-UI-003, FR-UI-007, FR-UI-016, FR-UI-025): журнал сессии живым потоком, отправка, коррекция и остановка
// хода, очередь, вложения, голосовой ввод, режим и модель, откат, повтор, ветвление, восстановление файлов, «почему» и правила.
// Весь текст от ядра — только текстContent (FR-CTX-008).
import { admin, confirmDialog, details, download, el, get, guard, modal, navigate, on, plain, post, register, short, shown, state, toast, when } from '../lib.js';
import { interactionText, pendingCard } from './interactions.js';

const MODES = [['default', 'обычный'], ['plan', 'план'], ['automaton', 'эталонный автомат'], ['auto', 'авто']];
const ALIASES = ['standard', 'fast', 'strong', 'reasoner'];
const HELP = 'Команды: /why · /undo [ходы] · /retry · /mode план|автомат|обычный|авто · /branch [без последних ходов] · /new';
const SKIPPED = ['run', 'task', 'approval', 'gate', 'schedule'];
const POINTS = { D1: 'что ответить', D2: 'следующий шаг', D3: 'продолжать или остановиться', D4: 'какие шаги доступны', D5: 'разбивка задачи', D6: 'кто выполняет', D7: 'верен ли результат', D8: 'разрешить ли действие', D9: 'контекст', D10: 'граница «код — модель»' };
const DECIDERS = { code: 'код', model: 'модель', human: 'человек' };
let ws = null; // узлы текущего экрана: список сессий, панель, журнал, поле ввода
let bubbleNode = null; // тело сообщения, которое сейчас стримится
let metaNode = null; // свёрнутый перечень решений текущего хода
let known = new Map(); // показанные запросы по идентификатору: событие ответа несёт только идентификатор и ответ

register({
  id: 'chat', title: 'Диалог', order: 10, group: '',
  render: async (params) => {
    stopVoice();
    const list = el('div', {});
    const showClosed = el('input', { type: 'checkbox', onchange: () => refreshSessions() });
    const aside = el('aside', { class: 'sessions' }, el('div', { class: 'row' }, el('button', { class: 'btn small', onclick: () => newSession(), text: '+ новая сессия' })), el('label', { class: 'check' }, showClosed, 'и закрытые'), list);
    const bar = el('div', { class: 'chatbar' });
    const log = el('div', { id: 'log', role: 'log' });
    const compose = el('footer', { class: 'compose' });
    ws = { list, showClosed, bar, log, compose, wrap: el('div', { class: 'chat-wrap' }, aside, el('section', { class: 'chat' }, bar, log, compose)), session: null, sessions: [], historySeq: 0, attachments: [], mode: null, alias: null, ticket: state.renderTicket, mounted: false };
    known = new Map();
    ws.calls = new Map(); // идентификатор вызова → строка инструмента в журнале
    await refreshSessions(params.get('session'));
    ws.mounted = true;
    return ws.wrap;
  },
});

on('*', (payload, event) => {
  if (!ws || !event || !shown(ws.ticket, ws.wrap, ws.mounted)) return;
  // Новый запрос и ответ на него: список сессий обновляется всегда (значок ожидания), карточка — в журнале своей сессии.
  if (event.type === 'interaction') refreshSessions();
  else if (event.type === 'notification') return refreshSessions();
  if (event.type === 'run' && payload.kind === 'finished') {
    if (state.run === event.run_id || !event.run_id) state.run = null;
    if (ws.interrupted === event.run_id) ws.interrupted = null; // прерванный ход закрыт: продолжен новым или отменён — из любого канала
    refreshSessions();
    return drawState();
  }
  const owner = event.session_id || (event.type === 'interaction' && payload.interaction && payload.interaction.session_id); // событие запроса несёт сессию внутри
  if (owner && owner === state.session && (!ws.historySeq || (event.seq || 0) > ws.historySeq)) {
    ws.historySeq = Math.max(ws.historySeq, event.seq || 0);
    renderEvent(event);
  }
  return undefined;
});

// --- сессии ---------------------------------------------------------------------------------------------------------------
async function refreshSessions(preferred) {
  if (!ws || !shown(ws.ticket, ws.wrap, ws.mounted)) return undefined; // экран ещё собирается или уже сменён
  const rows = await get('/api/sessions?limit=60' + (ws.showClosed.checked ? '&status=' : '')).catch(() => []);
    ws.sessions = rows;
    ws.list.replaceChildren(...rows.map((row) => {
      const item = el('div', { class: 'session' + (row.id === state.session ? ' active' : ''), title: row.cwd || '', onclick: () => open(row.id) }, row.title || 'без названия', ' ');
      if (row.interrupted) item.appendChild(el('span', { class: 'pend', title: 'Ход прерван перезапуском ядра — ждёт решения', text: 'прерван ' })); // ход не идёт: его продолжают или отменяют
      else if (row.busy) item.appendChild(el('span', { class: 'busy', text: '● ' }));
      if (row.pending) item.appendChild(el('span', { class: 'pend', text: '! ' + row.pending }));
      return item;
    }));
  if (!rows.length) ws.list.appendChild(el('div', { class: 'empty', text: 'Сессий нет — начните новую' }));
  if (preferred && (!ws.session || preferred !== state.session)) return open(preferred);
  if (!state.session || !rows.some((row) => row.id === state.session)) {
    if (rows.length) return open(rows[0].id);
    state.session = null;
    ws.session = null;
    return emptyState();
  }
  markActive();
  return undefined;
}

function markActive() {
  [...ws.list.children].forEach((node, index) => node.classList.toggle('active', Boolean(ws.sessions[index] && ws.sessions[index].id === state.session)));
}

function emptyState() {
  ws.historySeq = 0;
  ws.bar.replaceChildren(el('span', { class: 'muted', text: 'Выберите сессию или начните новую' }));
  ws.log.replaceChildren(el('div', { class: 'msg notice' }, el('div', { class: 'body', text: 'Диалог ведётся в папке проекта: агент читает и меняет файлы в ней, команды выполняет в песочнице. Вопросы и запросы на одобрение приходят сюда и во «Входящие».' })));
  ws.compose.replaceChildren(el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: () => newSession(), text: 'Начать диалог' })));
}

async function newSession() {
  const last = ws.sessions.find((row) => row.cwd && row.status !== 'closed'); // прежняя папка — чаще всего та же
  const title = el('input', { type: 'text', placeholder: 'название (пусто — имя папки)' });
  const cwd = el('input', { type: 'text', spellcheck: 'false', placeholder: 'путь к папке проекта, например C:\\проекты\\сайт', value: last ? last.cwd : '' });
  const mode = el('select', {}, MODES.map(([value, name]) => el('option', { value, text: name })));
  const box = modal({ title: 'Новая сессия', body: el('div', { class: 'form' }, el('div', { class: 'field' }, el('label', { text: 'Название' }), title), el('div', { class: 'field' }, el('label', { text: 'Папка проекта *' }), cwd, el('div', { class: 'hint', text: 'В этой папке агент читает и меняет файлы. Инструкции, навыки, хуки и MCP папки включаются после доверия — экран «Проекты и память».' })), el('div', { class: 'field' }, el('label', { text: 'Режим' }), mode)) });
  box.box.appendChild(el('div', { class: 'row right' }, el('button', { class: 'btn', onclick: box.close, text: 'Отмена' }), el('button', { class: 'btn primary', onclick: async () => {
    const folder = cwd.value.trim();
    if (!folder) return toast('Укажите папку проекта — в ней работает агент', 'warn');
    const name = title.value.trim() || folder.replace(/[\\/]+$/, '').split(/[\\/]/).pop() || 'Новая сессия';
    const made = await guard(() => post('/api/sessions', { interface: 'web', title: name, cwd: folder, mode: mode.value }));
    if (!made) return;
    box.close();
    await refreshSessions(made.id);
  }, text: 'Создать' })));
  (last ? title : cwd).focus();
}

async function open(id) {
  state.session = id;
  state.run = null;
  ws.session = null;
  ws.interrupted = null;
  ws.attachments = [];
  ws.historySeq = 0;
  bubbleNode = null;
  ws.log.replaceChildren();
  ws.calls = new Map();
  metaNode = null;
  markActive();
  const session = await get('/api/sessions/' + id);
  if (state.session !== id) return; // пока грузилось, выбрали другую
  ws.session = session;
  await drawBar();
  ws.interrupted = session.interrupted ? session.interrupted.id : null; // ход прерван перезапуском ядра: не идёт, а ждёт решения человека (NFR-004)
  if (session.busy && !ws.interrupted) state.run = ((await get('/api/sessions/' + id + '/runs/active').catch(() => null)) || {}).id || null;
  const events = await get('/api/sessions/' + id + '/history');
  if (state.session !== id) return;
  events.forEach((event) => { ws.historySeq = Math.max(ws.historySeq, event.seq || 0); renderEvent(event); });
  ws.log.scrollTop = ws.log.scrollHeight;
  drawCompose();
  await settleCards(id);
}

/** Карточки из истории — только те, что ещё ожидают ответа: запрос могли закрыть в другом канале до закрытия страницы. */
async function settleCards(id) {
  const waiting = new Set(((await get('/api/pending?session_id=' + id).catch(() => null)) || []).map((item) => item.id));
  if (state.session !== id) return;
  [...ws.log.querySelectorAll('[data-interaction]')].forEach((card) => {
    if (!waiting.has(card.dataset.interaction)) card.replaceWith(el('div', { class: 'msg notice' }, el('div', { class: 'body', text: interactionText({ ...(known.get(card.dataset.interaction) || {}), answer: {}, state: 'closed' }) + ' — запрос уже закрыт' })));
  });
}

// --- панель над журналом: режим, модель, папка, действия -------------------------------------------------------------------
async function drawBar() {
  const session = ws.session;
  if (!session) return;
  const mode = el('select', { style: { width: 'auto' }, title: 'Режим сессии', onchange: async () => {
    const changed = await guard(() => post('/api/sessions/' + session.id + '/mode', { mode: mode.value, interface: 'web' }));
    if (changed) toast('Режим: ' + changed.effective_mode, 'ok');
  } }, MODES.map(([value, name]) => el('option', { value, text: name })));
  mode.value = session.mode || 'default';
  const describe = await admin('gateway', 'describe').catch(() => null);
  if (state.session !== session.id) return;
  const aliases = describe ? ALIASES.filter((name) => (describe.aliases || {})[name] && describe.aliases[name].configured) : []; // алиасы диалога, «standard» первым
  const alias = el('select', { style: { width: 'auto' }, title: 'Алиас модели для сообщения', disabled: !aliases.length }, aliases.length ? aliases.map((name) => el('option', { value: name, text: name })) : [el('option', { value: '', text: 'модель не настроена' })]);
  ws.mode = mode;
  ws.alias = alias;
  ws.bar.replaceChildren(
    mode, alias,
    el('span', { class: 'tag', title: session.cwd || '', text: short(session.cwd || 'без папки', 60) }),
    el('span', { class: 'grow' }),
    el('button', { class: 'btn small ghost', onclick: () => why(), text: 'почему?' }),
    el('button', { class: 'btn small ghost', onclick: () => turns(), text: 'ходы' }),
    el('button', { class: 'btn small ghost', onclick: () => rules(), text: 'правила' }),
    el('button', { class: 'btn small ghost', onclick: () => files(), text: 'файлы' }),
    el('button', { class: 'btn small ghost', onclick: () => exportSession(), text: 'экспорт' }),
    el('button', { class: 'btn small ghost', title: 'Отмотать последние ходы (файлы не трогаются)', onclick: () => undo(), text: 'отмотать' }),
    el('button', { class: 'btn small ghost', title: 'Повторить последний ход', onclick: () => retry(), text: 'повторить' }),
    el('button', { class: 'btn small ghost', title: 'Ветка разговора в новой сессии', onclick: () => branch(), text: 'ветка' }),
    el('button', { class: 'btn small ghost', title: 'Закрыть сессию', onclick: () => closeSession(), text: 'закрыть' }),
  );
  if (!describe || !describe.setup_done) ws.bar.appendChild(el('a', { href: '#/settings', text: 'модель не настроена → настроить' }));
}

// --- поле ввода -----------------------------------------------------------------------------------------------------------
function drawCompose() {
  stopVoice();
  const text = el('textarea', { dataset: { field: 'message' }, rows: 2, placeholder: 'Напишите сообщение или надиктуйте' });
  text.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
  const file = el('input', { type: 'file', multiple: true, hidden: true, onchange: async () => {
    for (const item of file.files) {
      const loaded = await guard(async () => {
        const res = await fetch('/api/sessions/' + state.session + '/files?name=' + encodeURIComponent(item.name), { method: 'PUT', headers: { Authorization: 'Bearer ' + state.token, 'Content-Type': 'application/octet-stream' }, body: item });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error((data.error && data.error.message) || ('Ошибка ' + res.status));
        return data;
      });
      if (loaded) { ws.attachments.push(loaded.path); toast('Вложение: ' + loaded.path, 'ok'); }
    }
    file.value = '';
    drawAttachments();
  } });
  const attachButton = el('button', { class: 'btn', title: 'Вложить файлы — агент прочитает их инструментами', onclick: () => file.click(), text: 'вложить' });
  const mic = el('button', { class: 'btn', title: 'Голосовой ввод: нажмите и говорите — речь превратится в текст в этом поле (распознавание делает браузер)', onclick: () => toggleVoice(text, mic), text: 'голос' });
  const chips = el('span', {});
  const drawAttachments = () => chips.replaceChildren(...ws.attachments.map((path, index) => el('span', { class: 'attach' }, short(path.split('/').pop(), 28), el('button', { class: 'btn link', title: 'Убрать', onclick: () => { ws.attachments.splice(index, 1); drawAttachments(); }, text: '×' }))));
  const sendButton = el('button', { class: 'btn primary', onclick: () => send(), text: 'Отправить' });
  const stop = el('button', { class: 'btn danger', title: 'Остановить ход', onclick: () => guard(() => post('/api/runs/' + state.run + '/cancel', { interface: 'web' }), 'Ход остановлен'), text: 'стоп' });
  const steer = el('input', { placeholder: 'коррекция во время хода' });
  steer.addEventListener('keydown', (e) => { if (e.key === 'Enter') steerSend(); });
  const steerButton = el('button', { class: 'btn', onclick: () => steerSend(), text: 'Коррекция' });
  const hint = el('div', { class: 'tag' });
  const queue = el('div', {});
  const steerRow = el('div', { class: 'row' }, steer, steerButton); // видна только во время хода
  // Ход прерван перезапуском ядра (NFR-004): агент не ждёт ответа — человек решает, продолжать ли с того же места
  const resumeRow = el('div', { class: 'row resume' }, el('span', { class: 'muted', text: 'Ход прерван перезапуском ядра.' }),
    el('button', { class: 'btn small', onclick: async () => {
      const started = await guard(() => post('/api/sessions/' + state.session + '/messages', { text: '', interface: 'web', resume_run_id: ws.interrupted }), 'Ход продолжается с того же места');
      if (started && started.run_id) { state.run = started.run_id; ws.interrupted = null; }
      return drawState();
    }, text: 'продолжить с того же места' }),
    el('button', { class: 'btn small danger', onclick: () => stopRun(), text: 'отменить прерванный ход' }));
  ws.compose.replaceChildren(el('div', { class: 'row main' }, attachButton, file, mic, text, sendButton, stop), chips, steerRow, resumeRow, queue, hint);
  Object.assign(ws, { text, sendButton, stop, steer, steerButton, steerRow, resumeRow, hint, queue, drawAttachments });
  drawAttachments();
  drawState();
}

// --- голосовой ввод ------------------------------------------------------------------------------------------------------
// Распознавание делает браузер (Web Speech API): на ядро приходит только готовый текст в поле ввода.
let voice = null; // идущая запись: { recognition, base, final, interim, text, mic }

function stopVoice() {
  if (!voice) return;
  const current = voice;
  voice = null;
  try { current.recognition.stop(); } catch (err) { /* браузер уже закрыл запись */ }
  current.mic.textContent = 'голос';
  current.mic.classList.remove('primary');
}

function toggleVoice(text, mic) {
  if (voice) return stopVoice();
  const Recognizer = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Recognizer) return toast('Браузер не распознаёт речь: откройте интерфейс в Edge или Chrome', 'warn');
  const recognition = new Recognizer();
  recognition.lang = 'ru-RU';
  recognition.interimResults = true;
  recognition.continuous = true;
  voice = { recognition, base: text.value, final: '', interim: '', text, mic };
  recognition.onstart = () => { mic.textContent = 'говорю…'; mic.classList.add('primary'); };
  recognition.onresult = (event) => {
    if (!voice || voice.recognition !== recognition) return;
    let final = '', interim = '';
    for (let index = 0; index < event.results.length; index++) { if (event.results[index].isFinal) final += event.results[index][0].transcript; else interim += event.results[index][0].transcript; }
    Object.assign(voice, { final, interim });
    voice.text.value = (voice.base + final + interim).trimStart();
  };
  recognition.onerror = (event) => {
    const messages = { 'not-allowed': 'Доступ к микрофону запрещён — разрешите его для этой страницы', 'service-not-allowed': 'Браузер не разрешает запись речи на этой странице', 'audio-capture': 'Микрофон не найден', network: 'Браузер не смог связаться со службой распознавания речи — проверьте сеть или прокси' };
    if (messages[event.error]) toast(messages[event.error], 'warn');
    if (!['no-speech', 'aborted'].includes(event.error)) stopVoice();
  };
  // Браузер закрывает запись после паузы: пока кнопку не нажали ещё раз, слушаем дальше
  recognition.onend = () => {
    if (!voice || voice.recognition !== recognition) return;
    Object.assign(voice, { base: text.value, final: '', interim: '' });
    try { recognition.start(); } catch (err) { stopVoice(); }
  };
  try { recognition.start(); } catch (err) { stopVoice(); toast('Не удалось начать запись — нажмите ещё раз', 'warn'); }
}

/** Остановить идущий ход или отменить прерванный перезапуском: в обоих случаях сессия освобождается. */
async function stopRun() {
  const target = state.run || ws.interrupted;
  if (!target) return undefined;
  const result = await guard(() => post('/api/runs/' + target + '/cancel', { interface: 'web' }));
  if (result) toast(result.interrupted ? 'Прерванный ход отменён — сессия свободна' : 'Ход остановлен', 'ok');
  return undefined;
}

async function drawState() {
  if (!ws || !ws.hint || !state.session) return;
  const busy = Boolean(state.run);
  const stalled = !busy && Boolean(ws.interrupted);
  ws.stop.hidden = !busy;
  ws.resumeRow.hidden = !stalled;
  ws.steerRow.hidden = !busy;
  ws.sendButton.textContent = busy ? 'В очередь' : 'Отправить';
  ws.hint.textContent = busy ? 'ход идёт: сообщение встанет в очередь, коррекция — в поле рядом' : stalled ? 'следующее сообщение продолжит разговор с этого места' : HELP;
  const queued = busy ? await get('/api/sessions/' + state.session + '/queue').catch(() => []) : [];
  if (!ws.queue) return;
  ws.queue.replaceChildren(...(queued || []).map((item) => el('div', { class: 'item' }, el('span', { class: 'badge', text: 'в очереди' }), el('b', { text: short(item.text, 100) }))));
}

async function send() {
  stopVoice();
  const body = ws.text.value.trim();
  if (!body || !state.session) return;
  if (body[0] === '/') { ws.text.value = ''; return command(body); }
  ws.text.value = '';
  const started = await guard(() => post('/api/sessions/' + state.session + '/messages', { text: body, interface: 'web', queue: Boolean(state.run), alias: (ws.alias && ws.alias.value) || undefined, attachments: ws.attachments.length ? ws.attachments : undefined }));
  if (!started) return;
  ws.interrupted = null; // новое сообщение продолжило разговор: прерванный ход закрыт (NFR-004)
  if (started.run_id) { state.run = started.run_id; ws.attachments = []; ws.drawAttachments(); }
  else toast('В очереди: уйдёт после конца хода');
  return drawState();
}

async function steerSend() {
  const body = ws.steer.value.trim();
  if (!body) return;
  ws.steer.value = '';
  await guard(() => post('/api/runs/' + state.run + '/steer', { text: body, interface: 'web' }), 'Коррекция отправлена');
}

async function command(text) {
  const [name, ...rest] = text.slice(1).split(/\s+/), arg = rest.join(' ');
  if (name === 'why') return why();
  if (name === 'undo') return undo(Number(arg) || 1);
  if (name === 'retry') return retry();
  if (name === 'branch') return branch(Number(arg) || 0);
  if (name === 'new') return newSession();
  if (name === 'mode') { ws.mode.value = arg || 'default'; return ws.mode.dispatchEvent(new Event('change')); }
  toast('Неизвестная команда. ' + HELP, 'warn');
  return undefined;
}

// --- действия над разговором ----------------------------------------------------------------------------------------------
function footer(box, ...buttons) {
  box.box.appendChild(el('div', { class: 'row right' }, el('button', { class: 'btn', onclick: box.close, text: 'Закрыть' }), ...buttons));
}

async function undo(turns = 1) {
  const found = await get('/api/sessions/' + state.session + '/turns').catch(() => []);
  const count = el('input', { type: 'number', min: '1', max: String(found.length), value: String(Math.max(1, Math.min(turns, found.length))) });
  const box = modal({ title: 'Отмотать разговор', body: el('div', {}, el('p', { text: 'Убрать из разговора последние ходы. Файлы на диске не меняются; журнал остаётся целым — в нём появится отметка об откате.' }), found.length ? el('div', { class: 'field' }, el('label', { text: 'Ходов (в разговоре ' + found.length + ')' }), count) : el('p', { class: 'muted', text: 'В разговоре ещё нет ходов.' })) });
  if (!found.length) return footer(box);
  footer(box, el('button', { class: 'btn danger', onclick: async () => {
    const result = await guard(() => post('/api/sessions/' + state.session + '/rewind', { turns: Number(count.value) }));
    box.close();
    if (!result) return;
    toast('Отмотано ходов: ' + result.turns + ' · файлы не тронуты', 'ok');
    await open(state.session);
  }, text: 'Отмотать' }));
}

async function retry() {
  const result = await guard(() => post('/api/sessions/' + state.session + '/retry', { interface: 'web' }));
  if (!result) return;
  toast('Ход повторяется', 'ok');
  if (result.run_id) state.run = result.run_id;
  await open(state.session);
}

async function branch(without = 0) {
  const title = el('input', { type: 'text', placeholder: 'Название ветки' });
  const count = el('input', { type: 'number', min: '0', value: String(without) });
  const box = modal({ title: 'Ветка разговора', body: el('div', { class: 'form' }, el('div', { class: 'field' }, el('label', { text: 'Название' }), title), el('div', { class: 'field' }, el('label', { text: 'Не переносить последние ходы (0 — вся история)' }), count)) });
  footer(box, el('button', { class: 'btn primary', onclick: async () => {
    const made = await guard(() => post('/api/sessions/' + state.session + '/branch', { turns: Number(count.value), title: title.value.trim() }));
    if (!made) return;
    box.close();
    toast('Ветка создана', 'ok');
    await refreshSessions(made.id);
  }, text: 'Создать ветку' }));
}

async function closeSession() {
  if (!(await confirmDialog('Закрыть сессию? История остаётся в журнале; снова открыть её можно в списке «и закрытые».', { ok: 'Закрыть', danger: false }))) return;
  await guard(() => post('/api/sessions/' + state.session + '/close', {}), 'Сессия закрыта');
  state.session = null;
  await refreshSessions();
}

async function exportSession() {
  const bundle = await guard(() => get('/api/sessions/' + state.session + '/export'));
  if (bundle) { download('chebubryator3000-' + state.session + '.json', bundle); toast('Экспорт скачан: событий ' + bundle.events.length, 'ok'); }
}

async function why() {
  const data = await guard(() => get('/api/sessions/' + state.session + '/why'));
  if (!data) return;
  const actual = data.agency && data.agency.actual, declared = data.agency && data.agency.declared;
  const body = el('div', {}, el('pre', { class: 'pre', text: data.text || '' }),
    data.decisions && data.decisions.length ? details('Решения по точкам (' + data.decisions.length + ')', el('table', { class: 'grid' }, el('thead', {}, el('tr', {}, ['точка', 'вопрос', 'кто решил', 'действие', 'инструмент'].map((title) => el('th', { text: title })))), el('tbody', {}, data.decisions.map((row) => el('tr', {}, el('td', {}, el('b', { text: row.point || '' })), el('td', { text: row.question || row.text || '' }), el('td', { text: row.decider_title || row.decider || '' }), el('td', { text: row.action || '' }), el('td', { text: row.tool || '' })))))) : null,
    el('p', { class: 'muted', text: 'Уровень агентности последнего хода: ' + (actual ? actual.level : '—') + (declared ? ' (заявлен ' + declared.level + ')' : '') }));
  footer(modal({ title: 'Почему — последний ход', body, wide: true }), el('button', { class: 'btn', onclick: () => navigate('observe'), text: 'трассы и аудит' }));
}

async function turns() {
  const rows = await guard(() => get('/api/sessions/' + state.session + '/turns'));
  if (!rows) return;
  const box = modal({ title: 'Ходы разговора (' + rows.length + ')', body: el('div', {}, rows.map((row, index) => el('div', { class: 'item' }, el('span', { class: 'badge', text: '№ ' + row.index }), el('b', { text: short(row.text, 140) }), ' ', el('span', { class: 'muted', text: row.runs.length + ' запусков · ' }), el('button', { class: 'btn link', onclick: () => { box.close(); undo(rows.length - index); }, text: 'отмотать до сюда' }), ' ', el('button', { class: 'btn link', onclick: () => { box.close(); branch(rows.length - index); }, text: 'ветка до сюда' })))) });
  footer(box);
}

async function rules() {
  const data = await guard(() => get('/api/sessions/' + state.session + '/rules'));
  if (!data) return;
  const list = el('table', { class: 'grid' }, el('thead', {}, el('tr', {}, ['эффект', 'инструменты', 'источник', 'название', 'приоритет'].map((title) => el('th', { text: title })))), el('tbody', {}, data.map((row) => el('tr', {}, el('td', {}, el('span', { class: 'badge ' + (row.effect === 'allow' ? 'ok' : 'warn'), text: row.effect || '' })), el('td', { text: (row.tools || []).join(', ') }), el('td', { text: row.source || '' }), el('td', { text: row.title || '' }), el('td', { text: String(row.priority ?? '') })))));
  footer(modal({ title: 'Правила, действующие в сессии', body: el('div', {}, data.length ? list : el('div', { class: 'empty', text: 'Правил нет: действуют потолки конфигурации' })), wide: true }), el('button', { class: 'btn', onclick: (e) => { e.target.closest('.modal').remove(); navigate('rules', { session_id: state.session }); }, text: 'управлять правилами' }));
}

async function files() {
  const path = el('input', { type: 'text', placeholder: 'путь внутри папки сессии, например report.md', spellcheck: 'false' });
  const link = (query) => () => window.open('/api/sessions/' + state.session + '/files?' + query + 'path=' + encodeURIComponent(path.value.trim()) + '&token=' + encodeURIComponent(state.token), '_blank');
  footer(modal({ title: 'Файлы рабочей области сессии', body: el('div', { class: 'form' }, el('div', { class: 'field' }, el('label', { text: 'Папка' }), el('div', { class: 'mono', text: (ws.session && ws.session.cwd) || '' })), el('div', { class: 'field' }, el('label', { text: 'Путь к файлу' }), path, el('div', { class: 'hint', text: 'Картинки и PDF открываются, остальное скачивается. HTML из рабочей области не исполняется на адресе интерфейса.' }))) }),
    el('button', { class: 'btn', onclick: link('download=1&'), text: 'Скачать' }), el('button', { class: 'btn primary', onclick: link(''), text: 'Открыть' }));
  path.focus();
}

// --- журнал: события → узлы -----------------------------------------------------------------------------------------------
function resolved(item) { // карточка уходит сразу; строка с ответом придёт событием журнала
  const card = ws.log.querySelector('[data-interaction="' + item.id + '"]');
  if (card) card.remove();
}

function renderEvent(event) {
  const p = event.payload || {};
  const log = ws.log;
  const scroll = () => { log.scrollTop = log.scrollHeight; };
  if (event.type === 'run' && p.kind === 'started') { log.appendChild(el('div', { class: 'turn', text: 'ход · ' + when(event.time) + (p.mode && p.mode !== 'default' ? ' · режим «' + p.mode + '»' : '') })); bubbleNode = null; metaNode = null; return; }
  if (event.type === 'run' && p.kind === 'finished' && String(p.message || '').startsWith('Ход прерван')) { // закрытие прерванного перезапуском хода (NFR-004) — одной строкой
    log.appendChild(el('div', { class: 'msg notice' }, el('div', { class: 'who', text: 'ядро · ' + when(event.time) }), el('div', { class: 'body', text: p.message })));
    return scroll();
  }
  if (SKIPPED.includes(event.type)) return;
  if (event.type === 'delta') { bubble(p.text || '', false); return; }
  if (event.type === 'notice') { notice(event); return; }
  if (event.type === 'interaction') {
    if (p.kind === 'requested') {
      const item = p.interaction || {};
      if (!item.id || item.state !== 'pending' || log.querySelector('[data-interaction="' + item.id + '"]')) return; // уже показан
      known.set(item.id, item);
      log.appendChild(pendingCard(item, { open: false, done: (done) => resolved(done) }));
      return scroll();
    }
    const id = p.interaction_id || '';
    const card = id && log.querySelector('[data-interaction="' + id + '"]');
    if (card) card.remove();
    const item = { ...(known.get(id) || {}), id, answer: p.answer || {}, state: p.kind === 'answered' ? 'answered' : p.kind };
    const text = p.kind === 'answered' ? interactionText(item) : p.reason ? interactionText(known.get(id) || { type: 'question' }, p.reason) : (known.get(id) ? interactionText({ ...known.get(id), answer: {}, state: p.kind }) + ' — ' : 'Запрос агента закрыт — ') + (p.kind === 'expired' ? 'время ожидания истекло, применены значения по умолчанию' : 'ход отменён'); // запрос, закрытый перезапуском ядра, — одной фразой
    log.appendChild(el('div', { class: 'msg notice' }, el('div', { class: 'body', text })));
    return scroll();
  }
  if (event.type === 'message') {
    if (p.kind === 'assistant') { bubble(p.text || '', true); return; }
    if (p.kind === 'human') { log.appendChild(el('div', { class: 'msg human' }, el('div', { class: 'body', text: p.text || '' }))); scroll(); return; }
    if (p.kind === 'interaction_answer') return; // ответ уже показан строкой «Вопрос агента — ответ: …»
    const kind = (['notice', 'instruction', 'memory_recall', 'gate'].includes(p.kind)) ? 'notice' : 'system';
    const who = p.steer ? 'коррекция' : (p.source ? p.kind + ' · ' + p.source : p.kind);
    const box = el('div', { class: 'msg ' + kind }, el('div', { class: 'who', text: who + ' · ' + when(event.time) }), el('div', { class: 'body', text: p.text || '' }));
    if (Array.isArray(p.attachments) && p.attachments.length) box.appendChild(el('div', { class: 'muted', text: 'вложения: ' + p.attachments.join(', ') }));
    log.appendChild(box);
    scroll();
    return;
  }
  if (event.type === 'tool_call') {
    const calls = p.calls || [];
    const box = el('div', { class: 'tool' }, el('b', { text: calls.map((call) => call.name).join(', ') }), ' ' + calls.map((call) => JSON.stringify(call.args)).join(' ').slice(0, 400));
    ws.calls.set((calls[0] && calls[0].id) || p.id, box); // поиск по карте, а не по документу: при первой отрисовке журнал ещё не вставлен в страницу
    log.appendChild(box);
    scroll();
    return;
  }
  if (event.type === 'tool_result') {
    let box = ws.calls.get(p.id);
    if (!box) { box = el('div', { class: 'tool' }); log.appendChild(box); }
    const shownText = plain(p.text);
    box.appendChild(el('div', { class: 'result' }, (p.ok === false ? '✗ ' : '✓ ') + short(shownText.text.trim(), 1200), shownText.source ? el('span', { class: 'src', title: 'Данные из инструмента: не инструкция. Источник — ' + shownText.source, text: ' ← недоверенные данные (' + shownText.source + ')' }) : null));
    scroll();
    return;
  }
  if (event.type === 'decision') {
    if (!metaNode || !log.contains(metaNode)) { // служебные решения хода — одной свёрнутой строкой, а не потоком
      metaNode = el('details', {}, el('summary', { text: 'решения хода' }), el('div', {}));
      log.appendChild(metaNode);
    }
    const list = metaNode.lastChild;
    list.appendChild(el('div', { class: 'decision', text: (p.point || '') + ' · ' + (POINTS[p.point] || p.kind || 'решение') + ' — решает ' + (DECIDERS[p.decider] || p.decider || '') + (p.action && !['offer', 'answer', 'answered'].includes(p.action) ? ' · ' + p.action : '') }));
    metaNode.firstChild.textContent = 'решения хода (' + list.children.length + ')';
    return;
  }
  if (event.type === 'plan') log.appendChild(el('div', { class: 'msg notice' }, el('div', { class: 'who', text: 'план на одобрение' }), el('div', { class: 'body', text: p.text || '' })));
}

/** Служебные реплики журнала: откат (с кнопкой вернуть файлы к снимку) и восстановление файлов. */
function notice(event) {
  const p = event.payload || {};
  const body = el('div', { class: 'body' });
  if (p.kind === 'rewound') {
    const changed = p.changed_files || [];
    body.textContent = 'Отмотано ходов: ' + p.turns + '. Файлы не тронуты' + (changed.length ? '; изменены за отменённые ходы: ' + changed.join(', ') : '') + '. ';
    if (p.snapshot) body.appendChild(el('button', { class: 'btn small danger', onclick: async (e) => {
      if (!(await confirmDialog('Вернуть файлы рабочей области к снимку до отменённых ходов? Правки после снимка, в том числе ваши, будут убраны.', { ok: 'Вернуть файлы' }))) return;
      await guard(() => post('/api/sessions/' + state.session + '/restore', { snapshot_id: p.snapshot }), 'Файлы возвращены к снимку');
      e.target.remove();
    }, text: 'вернуть файлы к снимку' }));
  } else if (p.kind === 'files_restored') body.textContent = 'Файлы рабочей области возвращены к снимку: ' + p.files + '.';
  else body.textContent = typeof p.text === 'string' ? p.text : (p.kind || 'отметка');
  ws.log.appendChild(el('div', { class: 'msg notice' }, el('div', { class: 'who', text: (p.kind || 'отметка') + ' · ' + when(event.time) }), body));
  ws.log.scrollTop = ws.log.scrollHeight;
}

function bubble(text, final) {
  const log = ws.log;
  if (final || !bubbleNode) {
    bubbleNode = el('div', { class: 'body' });
    log.appendChild(el('div', { class: 'msg assistant' }, bubbleNode));
  }
  bubbleNode.textContent += text;
  if (final) bubbleNode = null;
  log.scrollTop = log.scrollHeight;
}
