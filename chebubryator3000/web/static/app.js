// Точка входа интерфейса chebubryator3000: ключ доступа, состояние ядра, мастер первой настройки, навигация, живой поток.
import './views/chat.js';
import './views/inbox.js';
import './views/tasks.js';
import './views/scheduler.js';
import './views/projects.js';
import './views/frameworks.js';
import './views/rules.js';
import './views/tools.js';
import './views/observe.js';
import './views/settings.js';
import './views/console.js';
import { admin, banner, buildNav, el, get, live, NAME, on, pollStatus, readToken, renderRoute, state, toast } from './lib.js';
import { openWizard, wizardNeeded } from './views/setup.js';

// Счётчик ожидающих запросов в шапке — сразу по событию (вопрос задан, одобрение дано), а не следующим опросом через 4 с.
on('interaction', () => pollStatus());
on('notification', () => pollStatus());

function noKey() {
  const view = document.getElementById('view');
  view.replaceChildren(el('section', { class: 'wrap' }, el('div', { class: 'card' }, el('h3', { text: 'Нужен ключ доступа' }),
    el('p', { text: 'Интерфейс открывается командой терминала — адрес содержит ключ доступа к вашему ядру:' }),
    el('pre', { class: 'pre', text: 'chebubryator3000 web\nchebubryator3000 desktop' }))));
}

let started = false;

async function boot() {
  if (started) return;
  started = true;
  const token = readToken();
  if (!token) return noKey();
  const settings = document.getElementById('settings-btn');
  if (settings) settings.onclick = () => { location.hash = '#/settings'; };
  // Экран рисуется сразу, а не после опроса ядра: первая проверка шлюза и песочницы после запуска может занять
  // несколько секунд — всё это время интерфейс не должен оставаться пустым.
  buildNav();
  window.addEventListener('hashchange', renderRoute);
  // Манифест операций спрашивается вместе с первым экраном: кнопки операций сразу получают описания, а консоль не пустеет.
  const manifest = get('/api/admin/manifest').then((value) => (state.manifest = value), () => null);
  const route = renderRoute();
  try {
    const status = await get('/api/status');
    drawVer(status);
    await manifest;
  } catch (err) {
    if (err.code === 'auth.required') { try { localStorage.removeItem('chebubryator3000.token'); } catch (e) { /* нет хранилища */ } return noKey(); }
    banner('Ядро не отвечает. Если оно перезапускается — страница подключится сама; иначе запустите его: chebubryator3000 web', 'warn', [el('button', { class: 'btn small', onclick: () => location.reload(), text: 'повторить' })]);
  }
  live();
  await route;
  await pollStatus();
  await maybeWizard();
}

function drawVer(status) {
  const node = document.getElementById('ver');
  if (node && status.version) node.textContent = 'v' + status.version;
}

async function maybeWizard() {
  try {
    const describe = await admin('gateway', 'describe');
    if (wizardNeeded(describe)) await openWizard(() => { location.hash = '#/chat'; });
    else if (!describe.aliases || !describe.aliases.standard || !describe.aliases.standard.configured) banner('Модель не настроена — ответы модели недоступны. ', 'warn', [el('button', { class: 'btn small', onclick: () => { location.hash = '#/settings'; }, text: 'настроить' })]);
  } catch (err) { /* без ядра маршрут уже показал состояние */ }
}

// Ядро остановилось или перезапустилось: плашка состояния и перечитывание текущего экрана после возвращения.
window.addEventListener('online', () => pollStatus());
let wasOffline = false;
const observer = setInterval(async () => {
  const before = state.online;
  await pollStatus();
  if (!before && state.online) {
    banner('', 'ok');
    renderRoute();
  }
  if (!state.online && !wasOffline) banner(NAME + ': ядро не отвечает — остановлено или перезапускается. Страница подключится сама.', 'warn');
  wasOffline = !state.online;
}, 4000);

boot().catch((err) => {
  const view = document.getElementById('view');
  if (view) view.replaceChildren(el('section', { class: 'wrap' }, el('div', { class: 'result bad', text: 'Интерфейс не запустился: ' + (err && err.message ? err.message : String(err)) })));
  toast('Интерфейс не запустился', 'warn');
});
