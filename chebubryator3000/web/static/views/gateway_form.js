// Форма шлюза (FR-UI-019, FR-UI-020, FR-LLM-014, FR-LLM-015): режим, провайдер, адрес, ключ, модель, эмбеддинги, окно и
// бюджет. Одна и та же форма — в мастере первой настройки и на экране настроек. Ключ уходит только в поле пароля и
// назад не возвращается: в отчётах лишь имя записи и факт сохранения.
import { admin, el, get, money, sleep } from '../lib.js';

const NON_CHAT = /embed|whisper|tts|rerank|moderation|audio|image|transcri|realtime|ocr|speech/i; // имена моделей не для диалога
const LONG_LIST = 20; // длиннее — агрегатор: модель выбирает владелец, форма не угадывает

/** Что подставить в поле «Модель» после проверки связи: прежний выбор, единственную модель или первую диалоговую. */
export function suggestModel(names, preferred) {
  if (preferred && names.includes(preferred)) return preferred;
  if (names.length === 1) return names[0];
  if (names.length > LONG_LIST) return '';
  return names.find((name) => !NON_CHAT.test(name)) || '';
}

/** Имя модели в каталоге ``<провайдер>/<модель>`` → имя у провайдера (без префикса провайдера). */
function wireName(target) {
  const name = String(target || '');
  return name.includes('/') ? name.split('/').slice(1).join('/') : name;
}

export function gatewayForm(describe, values = {}) {
  const providers = describe.providers || [];
  const byId = Object.fromEntries(providers.map((item) => [item.id, item]));
  const modes = describe.modes || [];
  const mode = el('select', { dataset: { field: 'mode' } }, modes.map((item) => el('option', { value: item.id, text: item.title })));
  const provider = el('select', { dataset: { field: 'provider' } }, providers.map((item) => el('option', { value: item.id, text: item.title + (item.local ? ' · локально' : '') + (item.direct ? '' : ' · нужен LiteLLM Proxy') })));
  const url = el('input', { type: 'text', dataset: { field: 'url' }, spellcheck: 'false', placeholder: 'адрес API, например https://openrouter.ai/api' });
  const key = el('input', { type: 'password', dataset: { field: 'key' }, autocomplete: 'new-password', spellcheck: 'false' });
  const model = el('input', { type: 'text', dataset: { field: 'model' }, spellcheck: 'false', list: 'model-options', placeholder: 'имя модели у провайдера' });
  const modelOptions = el('datalist', { id: 'model-options' });
  const strongModel = el('input', { type: 'text', dataset: { field: 'strong_model' }, spellcheck: 'false', list: 'model-options', placeholder: 'та же модель' });
  const embedProvider = el('input', { type: 'text', dataset: { field: 'embed_provider' }, spellcheck: 'false', placeholder: 'тот же провайдер' });
  const embedModel = el('input', { type: 'text', dataset: { field: 'embed_model' }, spellcheck: 'false', placeholder: 'необязательно' });
  const window = el('input', { type: 'number', dataset: { field: 'context_window' }, step: '1', placeholder: 'по умолчанию у провайдера' });
  const output = el('input', { type: 'number', dataset: { field: 'max_output' }, step: '1', placeholder: '8192' });
  const budget = el('input', { type: 'number', dataset: { field: 'budget_day' }, step: 'any', placeholder: 'дневной лимит, $; 0 — без лимита' });
  const note = el('div', { class: 'hint' });
  const modeNote = el('div', { class: 'hint' });
  const keyHint = el('div', { class: 'hint' });
  const keyState = el('span', {});
  const current = () => byId[provider.value] || { id: provider.value, key_env: '', needs_key: false, note: '', default_model: '', base_url: '', direct: true };

  // Адрес и модель — стандартные для выбранного провайдера; своими их делает владелец, а не прежний выбор.
  const applyDefaults = () => {
    const spec = current();
    url.value = spec.base_url || '';
    model.value = spec.default_model || '';
    strongModel.value = '';
  };
  const sync = () => {
    const spec = current();
    key.placeholder = spec.needs_key ? (keyState.textContent ? 'сохранён — введите новый, чтобы заменить' : 'вставьте ключ провайдера') : 'локальному серверу ключ не нужен';
    key.disabled = !spec.needs_key;
    note.textContent = spec.note || '';
    keyHint.textContent = spec.key_env ? 'Запись в .env шлюза: ' + spec.key_env : '';
    modeNote.textContent = (modes.find((item) => item.id === mode.value) || {}).note || '';
    urlField.hidden = mode.value !== 'direct'; // в режиме LiteLLM адрес шлюза — в конфиге ядра, не в этой форме
    [...provider.options].forEach((option) => { option.disabled = mode.value === 'direct' && option.value && byId[option.value] && !byId[option.value].direct; });
    if (provider.selectedOptions[0] && provider.selectedOptions[0].disabled) {
      const first = [...provider.options].find((option) => !option.disabled);
      if (first) { provider.value = first.value; applyDefaults(); }
    }
  };
  const syncKeyState = async () => {
    const spec = current();
    keyState.textContent = '';
    keyState.className = '';
    if (!spec.key_env) return sync();
    const fresh = await admin('gateway', 'describe').catch(() => null);
    const row = fresh && (fresh.providers || []).find((item) => item.id === spec.id);
    if (row && row.key_stored) { keyState.textContent = 'ключ сохранён (' + spec.key_env + ')'; keyState.className = 'mark ok'; }
    sync();
  };
  provider.addEventListener('change', () => { applyDefaults(); sync(); syncKeyState(); });
  mode.addEventListener('change', () => { sync(); });

  const urlField = el('div', { class: 'field' }, el('label', { text: 'Адрес API' }), url, el('div', { class: 'hint', text: 'Пусто — стандартный адрес провайдера. Для своего релея укажите адрес, заканчивающийся на /v1.' }));
  const form = el('div', { class: 'form' },
    el('div', { class: 'field' }, el('label', { text: 'Режим шлюза' }), mode, modeNote),
    el('div', { class: 'field' }, el('label', { text: 'Провайдер модели' }), provider, note),
    urlField,
    el('div', { class: 'field' }, el('label', { text: 'Ключ провайдера' }), key, keyHint, keyState),
    el('div', { class: 'field' }, el('label', { text: 'Модель' }), model, modelOptions, el('div', { class: 'hint', text: 'Имя модели у провайдера. «Проверить адрес и ключ» покажет список моделей этого ключа.' })),
    el('details', {}, el('summary', { text: 'Дополнительно: модель сложных задач, эмбеддинги, окно контекста, лимит вывода, бюджет' }),
      el('div', { class: 'grid2' },
        el('div', { class: 'field' }, el('label', { text: 'Модель сложных задач' }), strongModel, el('div', { class: 'hint', text: 'Синтез фреймворков и рассуждения. Пусто — та же модель, что для диалога; у отдельной модели она же запасная' })),
        el('div', { class: 'field' }, el('label', { text: 'Провайдер эмбеддингов' }), embedProvider),
        el('div', { class: 'field' }, el('label', { text: 'Модель эмбеддингов' }), embedModel, el('div', { class: 'hint', text: 'Без неё память ищет по словам, а не по смыслу' })),
        el('div', { class: 'field' }, el('label', { text: 'Окно контекста, токенов' }), window),
        el('div', { class: 'field' }, el('label', { text: 'Лимит вывода, токенов' }), output),
        el('div', { class: 'field' }, el('label', { text: 'Дневной бюджет, $' }), budget))));

  const fill = (data) => {
    mode.value = values.mode || (data.setup_done && data.mode ? data.mode : 'direct'); // новая установка начинается с прямого режима: без LiteLLM
    if (data.provider && byId[data.provider]) provider.value = data.provider;
    applyDefaults();
    if (data.mode === 'direct' && data.provider) url.value = data.url || url.value;
    if (data.model) model.value = wireName(data.model);
    strongModel.value = wireName(data.strong_model);
    if (data.budget_day !== undefined && data.budget_day !== null) budget.value = String(data.budget_day);
    const alias = (data.aliases || {}).embed;
    if (alias && alias.configured && alias.targets && alias.targets[0]) {
      const [pid, ...rest] = String(alias.targets[0]).split('/');
      embedProvider.value = pid;
      embedModel.value = rest.join('/');
    }
    sync();
  };
  mode.value = values.mode || (describe.setup_done && describe.mode ? describe.mode : 'direct');
  provider.value = values.provider || describe.provider || (providers.find((item) => item.direct && !item.local) || providers[0] || {}).id || '';
  applyDefaults();
  sync();
  if (values.fill !== false) fill(describe);
  const read = () => {
    const out = { mode: mode.value, provider: provider.value };
    const put = (name, value) => { if (value !== '' && value !== undefined && value !== null) out[name] = value; };
    if (mode.value === 'direct') put('base_url', url.value.trim());
    put('key', key.value.trim());
    put('model', model.value.trim());
    out.strong_model = strongModel.value.trim(); // всегда: пусто — вернуться за диалоговой моделью
    put('embed_provider', embedProvider.value.trim());
    put('embed_model', embedModel.value.trim());
    put('context_window', window.value.trim() ? Number(window.value) : '');
    put('max_output', output.value.trim() ? Number(output.value) : '');
    put('budget_day', budget.value.trim() ? Number(budget.value) : '');
    return out;
  };
  return { node: form, read, spec: current, mode, provider, url, key, model, strongModel, open: () => form.querySelector('details').open = true };
}

/** Проверка связи с значениями формы (ключ-кандидат не сохраняется): список моделей попадает в подсказки поля «Модель». */
export async function checkGateway(form) {
  const values = form.read();
  const spec = form.spec();
  const result = await admin('gateway', 'check', { url: values.base_url || '', key: values.key || '', key_env: spec.key_env || '' });
  const names = Array.isArray(result.models) ? result.models.filter((name) => typeof name === 'string' && name) : [];
  if (result.ok && names.length) {
    const list = form.node.querySelector('#model-options');
    if (list) list.replaceChildren(...names.slice(0, 500).map((name) => el('option', { value: name })));
    const typed = form.model.value.trim();
    if (!typed || typed === (spec.default_model || '')) form.model.value = suggestModel(names, spec.default_model || typed); // выбор владельца не заменяем
  }
  return result;
}

export function checkNode(result) {
  const box = el('div', { class: 'result ' + (result.ok ? 'ok' : 'bad') });
  box.appendChild(el('div', {}, el('span', { class: 'mark ' + (result.ok ? 'ok' : 'bad'), text: result.ok ? '✓ ' : '✗ ' }), result.detail || (result.ok ? 'адрес отвечает, ключ принят' : 'нет ответа'), result.latency_ms !== undefined ? ' · ' + result.latency_ms + ' мс' : '', result.status ? ' · код ' + result.status : ''));
  const names = Array.isArray(result.models) ? result.models : [];
  if (result.ok && names.length) box.appendChild(el('div', { class: 'muted', text: names.length <= 12 ? 'модели: ' + names.join(', ') : 'моделей доступно: ' + names.length + ' — список в подсказках поля «Модель»' }));
  if (!result.ok && result.error) box.appendChild(el('div', { class: 'muted', text: result.error }));
  if (result.usage) box.appendChild(el('div', { class: 'muted', text: 'модель: ' + (result.model || '') + ' · ' + (result.usage.input_tokens || 0) + '+' + (result.usage.output_tokens || 0) + ' ток. · ' + money(result.usage.cost) + ' $' }));
  if (result.text) box.appendChild(el('div', { text: 'Ответ: ' + result.text }));
  if (result.note) box.appendChild(el('div', { class: 'muted', text: result.note }));
  return box;
}

/** Сохранить настройки и перезапустить ядро; дождаться, пока ответит уже новый процесс — адрес и токен сохраняются (FR-UI-020). */
export async function applyAndRestart(values, waitNode) {
  const before = await get('/api/status').catch(() => null);
  const report = await admin('gateway', 'apply', values);
  await admin('core', 'restart', {});
  if (waitNode) waitNode.textContent = 'Настройки сохранены. Ядро перезапускается — ждём готовности…';
  for (let attempt = 0; attempt < 120; attempt++) {
    await sleep(1000);
    try {
      const status = await get('/api/status');
      if (!before || !before.pid || !status.pid || status.pid !== before.pid) return { report, status };
    } catch (err) { /* ещё поднимается */ }
  }
  throw new Error('Ядро не поднялось за 2 минуты после перезапуска — откройте терминал: chebubryator3000 doctor');
}

export function stateCard(describe) {
  const health = describe.health || {};
  const alias = describe.aliases || {};
  const rows = [
    ['режим', ((describe.modes || []).find((item) => item.id === describe.mode) || {}).title || describe.mode],
    ['провайдер', describe.provider || 'не выбран'],
    ['адрес', describe.url || '—'],
    ['модель', describe.model || 'не настроена'],
    ['сложные задачи', describe.strong_model || 'та же модель'],
    ['ключ', describe.key_env ? (describe.key_stored ? 'сохранён (' + describe.key_env + ')' : 'не задан (' + describe.key_env + ')') : 'не нужен'],
    ['связь', (health.ok ? 'готова' : health.detail && health.status ? 'нет связи' : 'не проверена') + (health.detail ? ' · ' + health.detail : '')],
    ['LiteLLM', describe.mode === 'direct' ? 'не нужен в прямом режиме' : describe.litellm && describe.litellm.installed ? 'установлен' + (describe.litellm.autostart ? ' · автозапуск' : '') : 'не установлен — нужен для этого режима'],
    ['эмбеддинги', alias.embed ? (alias.embed.configured ? 'модель ' + alias.embed.targets.join(', ') : 'не настроены — память ищет по словам') : 'не настроены'],
  ];
  if (describe.litellm && describe.litellm.note) rows.push(['шлюз', describe.litellm.note]);
  return el('dl', { class: 'kv' }, rows.flatMap(([key, value]) => [el('dt', { text: key }), el('dd', { text: String(value) })]));
}
