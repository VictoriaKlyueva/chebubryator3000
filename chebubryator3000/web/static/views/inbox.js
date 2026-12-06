// Входящие (FR-UI-005, FR-UI-006, FR-UI-008): вопросы и запросы на одобрение из любого канала — с объяснением, кто и
// почему спрашивает; лента уведомлений. Одобрение даёт только человек: кнопки работают от имени владельца.
import { el, get, guard, head, navigate, on, post, register, shown, state, when } from '../lib.js';
import { pendingCard } from './interactions.js';

let ctx = null;

register({ id: 'inbox', title: 'Входящие', order: 20, group: '', render });

on('interaction', (payload) => { if (payload && payload.kind === 'requested' && visible()) refresh(); });
on('notification', () => { if (visible()) refresh(); });

const visible = () => Boolean(ctx && shown(ctx.ticket, ctx.node, ctx.mounted)); // при первой отрисовке узел ещё не на странице

async function render() {
  const pendingBox = el('div', {});
  const notifyBox = el('div', {});
  const unread = el('input', { type: 'checkbox', onchange: () => loadNotifications() });
  const node = el('section', { class: 'wrap' },
    head('Ожидают ответа', el('button', { class: 'btn small', onclick: () => refresh(), text: 'обновить' })), pendingBox,
    head('Уведомления', el('label', { class: 'check' }, unread, 'только непрочитанные'), el('button', { class: 'btn small', onclick: () => sendDialog(), text: 'отправить в ленту' }), el('button', { class: 'btn small', onclick: () => guard(() => post('/api/notifications/read', {}), 'Отмечено прочитанным').then(loadNotifications), text: 'всё прочитано' })), notifyBox);
  ctx = { node, pendingBox, notifyBox, unread, ticket: state.renderTicket, mounted: false };
  await refresh();
  ctx.mounted = true;
  return node;
}

async function refresh() {
  await Promise.all([loadPending(), loadNotifications()]);
}

async function loadPending() {
  const items = await get('/api/pending').catch(() => []);
  if (!visible()) return;
  ctx.pendingBox.replaceChildren(...(items.length ? items.map((item) => pendingCard(item, { done: () => refresh() })) : [el('div', { class: 'empty', text: 'Ничего не ждёт ответа' })]));
}

async function loadNotifications() {
  const items = await get('/api/notifications?limit=80' + (ctx.unread.checked ? '&unread=1' : '')).catch(() => []);
  if (!visible()) return;
  ctx.notifyBox.replaceChildren(...(items.length ? items.map((note) => {
    const row = el('div', { class: 'item' + (note.read_at ? '' : ' unread') }, el('span', { class: 'badge' + (note.unread ? ' acc' : ''), text: note.kind || '' }), el('span', { text: when(note.created_at) + '  ' }), el('b', { text: note.text || '' }));
    if (note.session_id) row.appendChild(el('button', { class: 'btn link', onclick: () => navigate('chat', { session: note.session_id }), text: 'в диалог' }));
    if (!note.read_at) row.appendChild(el('button', { class: 'btn link', onclick: () => guard(() => post('/api/notifications/read', { ids: [note.id] }), null).then(loadNotifications), text: ' · прочитано' }));
    return row;
  }) : [el('div', { class: 'empty', text: 'Уведомлений нет' })]));
}

function sendDialog() {
  const kind = el('select', {}, ['reminder', 'task_done', 'task_assigned', 'task_comment', 'task_needs_human', 'review_requested', 'approval_requested', 'question_asked', 'budget_warning', 'framework', 'info'].map((value) => el('option', { value, text: value })));
  const text = el('textarea', { rows: 3, placeholder: 'Текст уведомления' });
  const session = el('input', { type: 'text', placeholder: 'сессия (необязательно)' });
  const box = el('div', { class: 'card' }, el('h3', { text: 'Отправить уведомление в ленту' }), el('div', { class: 'field' }, el('label', { text: 'Вид' }), kind), el('div', { class: 'field' }, el('label', { text: 'Текст' }), text), el('div', { class: 'field' }, el('label', { text: 'Сессия' }), session));
  box.appendChild(el('div', { class: 'row' }, el('button', { class: 'btn primary', onclick: async () => {
    if (!text.value.trim()) return;
    const made = await guard(() => post('/api/notifications', { kind: kind.value, text: text.value.trim(), session_id: session.value.trim() || null }), 'Отправлено');
    if (made) { box.remove(); await loadNotifications(); }
  }, text: 'Отправить' }), el('button', { class: 'btn', onclick: () => box.remove(), text: 'Скрыть' })));
  ctx.notifyBox.prepend(box);
}
