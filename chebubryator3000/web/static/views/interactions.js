// Ожидающие запросы (FR-UI-005, FR-UI-006, FR-UI-013): вопрос или запрос на одобрение — одна и та же карточка во
// «Входящих» и в журнале диалога, с объяснением, кто и почему спрашивает. Одобрение даёт только человек: кнопки работают
// от имени владельца. Текст от ядра — только текстContent.
import { el, guard, navigate, post, short } from '../lib.js';

const TITLES = { approval: 'одобрение', question: 'вопрос', plan: 'план', review: 'проверка', decision: 'решение' };
const VERDICTS = { allow: 'разрешено', allow_session: 'разрешено до конца сессии', deny: 'отклонено', approve: 'принято', reject: 'отклонено' };

/** Карточка ожидающего запроса. ``done`` зовётся после ответа; ``open`` — false, когда карточка уже внутри диалога. */
export function pendingCard(item, { done = null, open = true } = {}) {
  const p = item.payload || {};
  const headLine = el('h3', {}, el('span', { class: 'badge warn', text: TITLES[item.type] || item.type || 'запрос' }));
  const title = String(item.title || '').toLowerCase();
  const label = title.startsWith(String(TITLES[item.type] || item.type || ' ').toLowerCase()) ? '' : (item.title || ''); // вид запроса уже назван значком
  if (label) headLine.appendChild(document.createTextNode(' ' + label));
  if (open && item.session_id) headLine.appendChild(el('span', { class: 'ctx', text: 'из диалога «' + (item.session_title || item.session_id) + '»' + (item.cwd ? ' · ' + short(item.cwd, 70) : '') }));
  const card = el('div', { class: 'card ask', dataset: item.id ? { interaction: item.id } : {} }, headLine);
  const why = el('div', { class: 'why' });
  if (item.type === 'approval' && p.action) why.textContent = [p.action.tool, JSON.stringify(p.action.args || {})].filter(Boolean).join(' ') + (p.reason ? '\n' + p.reason : '');
  else if (item.type !== 'question') why.textContent = typeof p.reason === 'string' ? p.reason : JSON.stringify(p).slice(0, 800);
  if (why.textContent) card.appendChild(why);
  const actions = el('div', { class: 'actions' });
  if (item.type === 'question') {
    const inputs = (p.questions || []).map((question, index) => {
      const label = el('label', { text: question.header ? question.header + ' · ' + question.question : question.question });
      let input;
      if (question.options && question.options.length && !question.free_text) {
        input = el('select', {}, question.options.map((option) => el('option', { value: option, text: option })));
        input.value = question.default && question.options.includes(question.default) ? question.default : question.options[0];
      } else {
        input = el('input', { type: 'text', value: question.default || '', list: 'options-' + item.id + '-' + index });
        if (question.options && question.options.length) card.appendChild(el('datalist', { id: 'options-' + item.id + '-' + index }, question.options.map((option) => el('option', { value: option }))));
      }
      card.appendChild(el('div', { class: 'field' }, label, input));
      return input;
    });
    actions.appendChild(el('button', { class: 'btn primary', onclick: async () => {
      const answered = await guard(() => post('/api/interactions/' + item.id + '/answer', { answer: { answers: inputs.map((input) => ({ text: input.value })) }, interface: 'web' }), 'Ответ отправлен');
      if (answered && done) done(item);
    }, text: 'Ответить' }));
  } else if (item.type === 'approval') {
    actions.appendChild(el('button', { class: 'btn primary', onclick: () => decide(item, 'allow', done), text: 'Разрешить' }));
    actions.appendChild(el('button', { class: 'btn', title: 'Разрешить это действие до конца сессии', onclick: () => decide(item, 'allow_session', done), text: 'На сессию' }));
    actions.appendChild(el('button', { class: 'btn danger', onclick: () => decide(item, 'deny', done), text: 'Отклонить' }));
  } else {
    actions.appendChild(el('button', { class: 'btn primary', onclick: () => decide(item, 'approve', done), text: 'Принять' }));
    actions.appendChild(el('button', { class: 'btn danger', onclick: () => decide(item, 'reject', done), text: 'Отклонить' }));
  }
  if (open && item.session_id) actions.appendChild(el('button', { class: 'btn', onclick: () => navigate('chat', { session: item.session_id }), text: 'открыть диалог' }));
  card.appendChild(actions);
  return card;
}

async function decide(item, decision, done) {
  const result = await guard(() => post('/api/interactions/' + item.id + '/approve', { decision, comment: '', interface: 'web' }), decision === 'deny' || decision === 'reject' ? 'Отклонено' : 'Одобрено');
  if (done) done(item, decision);
  return result;
}

/** Запрос одной строкой — для журнала диалога после ответа; ``note`` — когда запрос закрыт не ответом, а обстоятельством
 * (ход прерван перезапуском ядра). */
export function interactionText(item, note = '') {
  const answer = item.answer || {};
  const title = item.type === 'question' ? 'Вопрос агента' : (TITLES[item.type] || 'Запрос')[0].toUpperCase() + (TITLES[item.type] || 'запрос').slice(1);
  if (note) return title + ' — ' + note;
  if (item.type === 'question') {
    const given = (answer.answers || []).map((entry) => (typeof entry === 'string' ? entry : entry && entry.text)).filter(Boolean);
    return 'Вопрос агента' + (given.length ? ' — ответ: ' + given.join('; ') : '') + (item.state === 'expired' ? ' — время ожидания истекло, применены значения по умолчанию' : item.state === 'cancelled' ? ' — ход отменён' : '');
  }
  const verdict = answer.decision || '';
  const name = (TITLES[item.type] || 'Запрос')[0].toUpperCase() + (TITLES[item.type] || 'запрос').slice(1);
  if (item.state === 'cancelled') return name + ' — ход отменён, действие не выполнено';
  return name + ' — ' + (VERDICTS[verdict] || verdict || 'закрыт') + (answer.comment ? ' («' + answer.comment + '»)' : '');
}
