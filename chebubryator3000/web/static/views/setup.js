// Мастер первой настройки (FR-UI-019): модель за три шага прямо в интерфейсе — провайдер и ключ, проверка связи и
// выбор модели, сохранение с перезапуском ядра. Ничего устанавливать не нужно: прямой режим без LiteLLM.
import { admin, el, toast } from '../lib.js';
import { applyAndRestart, checkGateway, checkNode, gatewayForm } from './gateway_form.js';

let current = null; // узел открытого мастера (один на страницу)

export function wizardOpen() {
  return Boolean(current && document.body.contains(current));
}

/** Нужен ли мастер: первичная настройка не пройдена (провайдер не выбран). */
export function wizardNeeded(describe) {
  return Boolean(describe) && (!describe.setup_done || !describe.provider);
}

/** Открыть мастер; ``onDone`` зовётся после успешного сохранения. Возвращает false, если мастер не нужен. */
export async function openWizard(onDone) {
  if (wizardOpen()) return true;
  const describe = await admin('gateway', 'describe');
  if (!wizardNeeded(describe)) return false;
  const form = gatewayForm(describe);
  const result = el('div', {});
  const wait = el('div', { class: 'muted' });
  const close = () => { if (current) current.remove(); current = null; };
  const check = el('button', { class: 'btn', id: 'wizard-check', onclick: async () => {
    check.disabled = true;
    try {
      const checked = await checkGateway(form);
      result.replaceChildren(checkNode(checked));
      mark(checked.ok ? 1 : 0);
    } catch (err) {
      result.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) }));
    } finally {
      check.disabled = false;
    }
  }, text: '2 · Проверить адрес и ключ' });
  const save = el('button', { class: 'btn primary', id: 'wizard-save', onclick: async () => {
    const values = form.read();
    if (!values.model) {
      result.replaceChildren(el('div', { class: 'result bad', text: 'Сначала укажите модель: нажмите «Проверить адрес и ключ» — список моделей появится в подсказках поля.' }));
      return;
    }
    save.disabled = true;
    check.disabled = true;
    mark(2);
    wait.textContent = 'Сохраняем и перезапускаем ядро — ждём готовности…';
    try {
      const done = await applyAndRestart(values, wait);
      wait.textContent = '';
      result.replaceChildren(el('div', { class: 'result ok', text: 'Готово: ' + done.report.provider + ' · ' + done.report.model + '. Ядро перезапущено и отвечает.' }));
      toast('Настройка завершена', 'ok');
      close();
      if (onDone) onDone(done);
    } catch (err) {
      wait.textContent = '';
      result.replaceChildren(el('div', { class: 'result bad', text: err.message || String(err) }));
      mark(1);
    } finally {
      save.disabled = false;
      check.disabled = false;
    }
  }, text: '3 · Сохранить и начать' });
  const steps = el('div', { class: 'steps' }, el('div', { class: 'step on', text: '1 · Провайдер и ключ' }), el('div', { class: 'step', text: '2 · Проверка и модель' }), el('div', { class: 'step', text: '3 · Сохранение' }));
  const mark = (index) => steps.querySelectorAll('.step').forEach((node, at) => node.classList.toggle('on', at === index));
  const skip = el('button', { class: 'btn', id: 'wizard-skip', onclick: close, text: 'Настроить позже' });
  const later = el('span', { class: 'muted', text: 'Без модели «эталонный автомат» и управление задачами работают, но ответы модели недоступны. Вернуться сюда: Настройки → модель и шлюз.' });
  const box = el('div', { class: 'box wizard' },
    el('h2', { text: 'Первичная настройка — подключим модель' }),
    el('p', { class: 'muted', text: 'Три шага, около минуты. Ничего устанавливать не нужно: ядро говорит с провайдером напрямую. Ключ уйдёт только в ~/.chebubryator3000/gateway/.env и не будет показываться.' }),
    steps, form.node, el('div', { class: 'row' }, check, save, wait), result, el('div', { class: 'row' }, skip, later));
  current = el('div', { class: 'modal wide', 'data-test': 'wizard' }, box);
  document.body.appendChild(current);
  form.key.focus();
  return true;
}
