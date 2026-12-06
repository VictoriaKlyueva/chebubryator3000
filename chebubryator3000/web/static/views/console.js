// Консоль (FR-UI-018): любая операция ядра — формой по манифесту. Гарантия «всё доступно из интерфейса»: здесь
// перечислена каждая операция каждого домена; опасные помечены и требуют подтверждения.
import { el, get, head, register, renderResult, runOperation, state } from '../lib.js';

register({ id: 'console', title: 'Консоль', order: 110, group: 'Настройка', render });

async function render() {
  // экран мог открыться прямой ссылкой раньше, чем страница получила манифест
  if (!state.manifest) await get('/api/admin/manifest').then((value) => (state.manifest = value), () => []);
  const search = el('input', { type: 'search', placeholder: 'поиск: название, домен или операция (например gateway.apply)' });
  const ops = el('div', { class: 'ops' });
  const work = el('div', {});
  const count = el('span', { class: 'muted' });
  const list = () => {
    const needle = search.value.trim().toLowerCase();
    ops.replaceChildren();
    let shown = 0;
    (state.manifest || []).forEach((group) => {
      const domains = group.domains.map((domain) => ({ ...domain, operations: domain.operations.filter((spec) => !needle || (spec.title + ' ' + domain.title + ' ' + domain.id + '.' + spec.name).toLowerCase().includes(needle)) })).filter((domain) => domain.operations.length);
      domains.forEach((domain) => {
        ops.appendChild(el('h4', { text: group.title + ' · ' + domain.title }));
        domain.operations.forEach((spec) => {
          shown += 1;
          ops.appendChild(el('button', { title: domain.id + '.' + spec.name + (spec.danger ? ' — требует подтверждения' : ''), onclick: async () => {
            const value = await runOperation(domain.id, spec);
            if (value === null || value === undefined) return;
            work.replaceChildren(el('h2', { text: spec.title + ' — результат' }), renderResult(value, spec.view));
          } }, (spec.danger ? '! ' : '') + spec.title));
        });
      });
    });
    count.textContent = 'показано операций: ' + shown;
  };
  search.addEventListener('input', list);
  list();
  return el('section', { class: 'wrap' }, head('Консоль операций', count),
    el('p', { class: 'muted', text: 'Каждая операция ядра открывается формой; результат — ниже. ! — действие необратимо или меняет поведение системы: интерфейс спросит подтверждение. Секреты вводятся полем пароля и не возвращаются.' }),
    el('div', { class: 'console' }, el('div', {}, search, ops), work));
}
