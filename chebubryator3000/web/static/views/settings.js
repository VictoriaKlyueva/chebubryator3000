// Настройки (FR-UI-009, FR-UI-019, FR-UI-020, FR-UI-023, FR-UI-024, FR-LLM-015): модель и шлюз, ядро (перезапуск и остановка
// кнопкой), уведомления в Telegram, окно приложения и ярлык, диагностика.
import { admin, buildForm, confirmDialog, el, get, guard, head, kv, op, opButton, register, renderResult, section, table, tabs, toast } from '../lib.js';
import { applyAndRestart, checkGateway, checkNode, gatewayForm, stateCard } from './gateway_form.js';

const PARTS = [['model', 'модель и шлюз'], ['core', 'ядро'], ['channels', 'уведомления'], ['app', 'приложение'], ['diag', 'диагностика']];
const SHOW = { model, core, channels: notify, app, diag };
let ctx = null;

register({ id: 'settings', title: 'Настройки', order: 100, group: 'Настройка', render });

async function render(params) {
  ctx = { body: el('div', {}), part: params.get('tab') || 'model' };
  ctx.node = el('section', { class: 'wrap' }, head('Настройки'), tabs(PARTS, ctx.part, (id) => show(id)), ctx.body);
  await show(ctx.part);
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

// --- модель и шлюз --------------------------------------------------------------------------------------------------------
async function model(box) {
  const describe = await admin('gateway', 'describe');
  const form = gatewayForm(describe);
  const result = el('div', {});
  const wait = el('div', { class: 'muted' });
  const busy = async (button, work, okText) => {
    button.disabled = true;
    wait.textContent = 'Работаем…';
    try { await work(); if (okText) toast(okText, 'ok'); } catch (err) { result.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) })); } finally { button.disabled = false; wait.textContent = ''; }
  };
  const check = el('button', { class: 'btn', onclick: () => busy(check, async () => result.replaceChildren(checkNode(await checkGateway(form)))), text: 'Проверить адрес и ключ' });
  const test = el('button', { class: 'btn', title: 'Настоящий короткий вызов модели по сохранённым настройкам', onclick: () => busy(test, async () => result.replaceChildren(checkNode(await admin('gateway', 'test', { alias: 'standard' })))), text: 'Тестовый вызов модели' });
  const save = el('button', { class: 'btn primary', onclick: () => busy(save, async () => {
    const values = form.read();
    if (!values.provider) throw new Error('Выберите провайдера модели');
    if (!values.model) throw new Error('Укажите имя модели — «Проверить адрес и ключ» покажет доступные');
    if (!(await confirmDialog('Сохранить настройки и перезапустить ядро? Идущие ходы будут прерваны и восстановлены; страница подключится сама.', { ok: 'Сохранить и перезапустить', danger: false }))) return;
    const done = await applyAndRestart(values, wait);
    wait.textContent = '';
    result.replaceChildren(el('div', { class: 'result ok', text: 'Сохранено: ' + done.report.provider + ' · ' + done.report.model + ' · режим ' + done.report.mode + '. Ядро перезапущено и отвечает.' }));
    toast('Настройки применены', 'ok');
    await model(box);
  }), text: 'Сохранить и перезапустить' });
  const keys = el('div', {});
  const loadKeys = async () => {
    const fresh = await admin('gateway', 'describe');
    const names = fresh.key_names || [];
    keys.replaceChildren(el('p', { class: 'muted', text: 'Файл ключей: ' + fresh.env_file + ' — значения хранятся только в нём и никогда не показываются.' }),
      el('div', { class: 'row' }, ...names.map((name) => el('span', { class: 'attach' }, name, el('button', { class: 'btn link', title: 'Удалить запись', onclick: async () => {
        if (!(await confirmDialog('Удалить ключ ' + name + '? Если ядро работает с ним, модель перестанет отвечать.', { ok: 'Удалить' }))) return;
        await guard(() => admin('gateway', 'remove_key', { name }), 'Ключ удалён');
        await model(box);
      }, text: 'убрать' }))), opButton('gateway', 'set_key', '+ записать ключ', {}, () => model(box))));
  };
  await loadKeys();
  const aliases = Object.entries(describe.aliases || {}).map(([name, item]) => ({ alias: name, targets: (item.targets || []).join(', '), configured: item.configured ? 'да' : 'нет' }));
  box.replaceChildren(
    section('Сейчас', stateCard(describe), el('div', { class: 'hint', text: 'клавиши: «Проверить» не тратит деньги на модель — только список моделей; «Тестовый вызов» — один короткий настоящий вызов' })),
    section('Настройки', form.node, el('div', { class: 'row' }, save, check, test), wait, result),
    section('Ключи в .env шлюза', keys),
    section('Алиасы моделей', table(aliases, [['alias', 'алиас'], ['targets', 'модели'], ['configured', 'настроен']]), el('p', { class: 'muted', text: 'standard и fast — диалог, strong и reasoner — сложные шаги, embed — embeddings для памяти. Алиас можно выбрать для сообщения в диалоге.' })),
  );
}

// --- ядро -----------------------------------------------------------------------------------------------------------------
async function core(box) {
  const info = await admin('core', 'describe');
  const status = await get('/api/status').catch(() => ({}));
  const facts = [
    ['версия', info.version], ['процесс', info.pid], ['Python', info.python], ['платформа', info.platform], ['адрес', info.url],
    ['работает', info.uptime_s ? Math.round(info.uptime_s / 60) + ' мин' : '—'], ['режим шлюза', info.gateway_mode],
    ['инструментов', info.tools], ['навыков', info.skills], ['ожидают ответа', status.pending ?? '—'], ['планировщик', status.scheduler && status.scheduler.running ? 'идёт' : 'стоит'],
  ];
  const paths = Object.entries(info.paths || {}).map(([name, path]) => [name, path]);
  const log = el('div', {});
  const restart = el('button', { class: 'btn primary', disabled: !info.restartable, title: info.restartable ? '' : 'ядро запущено без службы процесса', onclick: async () => {
    if (!(await confirmDialog('Перезапустить ядро? Открытые вкладки подключатся сами; идущие ходы будут прерваны и восстановлены.', { ok: 'Перезапустить', danger: false }))) return;
    const asked = await guard(() => admin('core', 'restart', {}), 'Ядро перезапускается');
    if (!asked || !asked.restarting) return;
    for (let attempt = 0; attempt < 90; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, 1000));
      try { await get('/api/status'); toast('Ядро перезапущено', 'ok'); return core(box); } catch (err) { /* поднимается */ }
    }
    return toast('Ядро не отвечает после перезапуска — см. журнал демона', 'warn');
  }, text: 'Перезапустить ядро' });
  const stop = el('button', { class: 'btn danger', disabled: !info.stoppable, onclick: async () => {
    if (!(await confirmDialog('Остановить ядро? Интерфейс перестанет отвечать. Запустить снова: chebubryator3000 web или окно приложения.', { ok: 'Остановить' }))) return;
    await guard(() => admin('core', 'stop', {}), 'Ядро останавливается');
  }, text: 'Остановить ядро' });
  box.replaceChildren(
    section('О ядре', kv(facts), el('div', { class: 'row', style: { marginTop: '10px' } }, restart, stop, el('button', { class: 'btn', onclick: () => core(box), text: 'обновить' }))),
    section('Файлы', kv(paths), el('p', { class: 'muted', text: 'Каталог владельца: ' + info.home })),
    section('Журнал демона — запуск, остановка, автозапуск шлюза', el('div', { class: 'row' }, el('button', { class: 'btn small', onclick: async () => {
      const lines = await guard(() => admin('core', 'daemon_log', { lines: 60 }));
      log.replaceChildren(el('pre', { class: 'json', text: (lines || []).join('\n') || '(пусто)' }));
    }, text: 'показать последние строки' })), log),
    section('Что ещё здесь настраивается', el('div', { class: 'row' }, el('a', { href: '#/rules', text: 'права, точки решений, конфигурация, бюджеты' }), el('span', { class: 'muted', text: '·' }), el('a', { href: '#/settings?tab=channels', text: 'уведомления в Telegram' }), el('span', { class: 'muted', text: '·' }), el('a', { href: '#/console', text: 'консоль всех операций' }))),
  );
  if (info.gateway_note) box.prepend(section('Шлюз', el('div', { text: info.gateway_note })));
}

// --- уведомления ---------------------------------------------------------------------------------------------------------
async function notify(box) {
  const channel = (await admin('channels', 'list')).channel;
  const result = el('div', {});
  const found = el('div', {});
  const busy = async (button, work) => {
    button.disabled = true;
    try { await work(); } catch (err) { result.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) })); } finally { button.disabled = false; }
  };
  const form = buildForm(op('channels', 'set').args, { chat_id: channel.chat_id || '', mirror: channel.mirror });
  const save = el('button', { class: 'btn primary', onclick: () => busy(save, async () => {
    const { values, errors } = form.read();
    if (errors.length) throw new Error(errors.join('; '));
    const saved = await admin('channels', 'set', values);
    toast(saved.ready ? 'Канал Telegram включён' : 'Сохранено, но канал не готов: ' + saved.missing, saved.ready ? 'ok' : 'warn');
    await notify(box);
  }), text: 'Сохранить' });
  const find = el('button', { class: 'btn', onclick: () => busy(find, async () => {
    const list = (await admin('channels', 'chats')).chats || [];
    found.replaceChildren(el('p', { class: 'muted', text: list.length ? 'Боту писали отсюда — выберите, кому отвечать:' : 'Боту ещё никто не писал: отправьте ему любое сообщение из своего Telegram и нажмите ещё раз.' }),
      el('div', { class: 'row' }, ...list.map((item) => el('button', { class: 'btn', onclick: () => { form.node.querySelector('[data-arg="chat_id"]').value = item.chat_id; }, text: [item.title, item.username ? '@' + item.username : '', item.type].filter(Boolean).join(' · ') + ' · ' + item.chat_id }))));
  }), text: 'Найти получателя' });
  const test = el('button', { class: 'btn', onclick: () => busy(test, async () => {
    const check = await admin('channels', 'test');
    result.replaceChildren(el('div', { class: 'result ' + (check.sent ? 'ok' : 'bad'), text: check.sent ? 'Отправлено — проверьте Telegram' : 'Не отправлено: ' + (check.error || check.status) }));
  }), text: 'Отправить проверочное' });
  box.replaceChildren(
    section('Telegram', kv([['состояние', channel.ready ? 'настроен' : 'не настроен — ' + channel.missing], ['получатель', channel.chat_id || '—'], ['ключ бота', channel.token_set ? 'записан' : 'не записан'], ['каждое уведомление ядра', channel.mirror ? 'уходит в канал' : 'остаётся в ленте интерфейса']]),
      el('p', { class: 'muted', text: 'Бот не может начать разговор сам: сначала отправьте ему любое сообщение из своего Telegram. Ключ бота хранится в хранилище секретов и на страницу не попадает.' }),
      el('div', { class: 'row' }, opButton('secret', 'set', channel.token_set ? 'Заменить ключ бота' : 'Записать ключ бота', { name: 'TELEGRAM_BOT_TOKEN' }, () => notify(box)))),
    section('Получатель', form.node, el('div', { class: 'row' }, save, find), found),
    section('Проверка', el('div', { class: 'row' }, test, el('span', { class: 'muted', text: 'одно сообщение тем же путём, что и уведомления' })), result),
  );
}

// --- приложение ----------------------------------------------------------------------------------------------------------
async function app(box) {
  const info = await admin('desktop', 'describe');
  const facts = [
    ['окно приложения', info.window ? 'доступно — ' + info.browser : 'браузер с режимом окна не найден: откроется браузер по умолчанию'],
    ['профиль окна', info.profile], ['команда ярлыка', info.launcher.join(' ')],
    ['ярлыки', info.shortcuts.length ? info.shortcuts.join('; ') : 'не созданы'],
  ];
  const made = (value) => { toast(value.created ? 'Ярлык создан: ' + value.created.join(', ') : 'Готово', 'ok'); return app(box); };
  const tools = el('div', { class: 'row' },
    opButton('desktop', 'open', 'Открыть окно приложения', {}, null),
    opButton('desktop', 'shortcut', 'Ярлык в меню «Пуск»', { desktop: false }, made),
    opButton('desktop', 'shortcut', 'Ярлык в меню «Пуск» и на рабочем столе', { desktop: true }, made),
    opButton('desktop', 'remove_shortcut', 'Удалить ярлыки', { desktop: true }, () => app(box)));
  box.replaceChildren(
    section('Окно приложения', kv(facts), tools, el('p', { class: 'muted', text: 'Окно — это тот же интерфейс на движке установленного Edge или Chrome: без вкладок и адресной строки, со своим профилем. Ядро работает в фоне; закрытие окна его не останавливает. Из терминала то же делает команда chebubryator3000 desktop.' })),
    section('Установленные браузеры', table(info.browsers || [], [['title', 'браузер'], ['path', 'путь']])),
  );
}

// --- диагностика ---------------------------------------------------------------------------------------------------------
async function diag(box) {
  const result = el('div', {});
  const network = el('input', { type: 'checkbox', checked: true });
  const run = el('button', { class: 'btn primary', onclick: async () => {
    run.disabled = true;
    try { result.replaceChildren(renderResult(await admin('doctor', 'run', { network: network.checked }), 'doctor')); } catch (err) { result.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) })); } finally { run.disabled = false; }
  }, text: 'Проверить установку' });
  const auto = el('div', {});
  box.replaceChildren(
    section('Проверка установки', el('div', { class: 'row' }, run, el('label', { class: 'check' }, network, 'проверять связь с моделью')), el('p', { class: 'muted', text: 'То же, что chebubryator3000 doctor в терминале: интерпретатор, каталог, конфигурация, шлюз, песочница.' }), result),
    section('Эталонный автомат', el('div', { class: 'row' }, opButton('automaton', 'run', 'Прогнать таблицу проверочных реплик', {}, (value) => auto.replaceChildren(el('div', { class: 'result ' + (value.ok ? 'ok' : 'bad'), text: (value.ok ? 'все реплики совпали, уровень L0' : 'есть расхождения') + ' · ' + value.passed + ' из ' + value.total })))), el('p', { class: 'muted', text: 'Таблица реплик проходит через ядро без модели (FR-UI-011): каждая должна совпасть и пройти проверку кодом.' }), auto),
    section('Оценка качества и готовность окружения', el('div', { class: 'row' }, el('a', { href: '#/tools', text: 'оценка (eval), blueprint, процедуры, OpenSpec' }), el('span', { class: 'muted', text: '·' }), el('a', { href: '#/observe', text: 'трассы, аудит, журналы' }))),
  );
}
