(() => {
  const root = document.querySelector('#progress-relations');
  const progress = root.dataset.key;
  const api = '/api/radar/world/relations';
  const message = document.querySelector('#relation-status');
  const search = document.querySelector('#source-search');
  const results = document.querySelector('#source-results');
  const proposal = document.querySelector('#proposal');
  const fields = document.querySelector('#proposal-fields');

  function el(tag, text = '') {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }

  async function request(path, body) {
    const options = body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify(body)} : {};
    const response = await fetch(api + path, options);
    const result = await response.json();
    if (!response.ok) {
      throw new Error(typeof result.detail === 'string' ? result.detail : '字段不符合要求，请检查后重试。');
    }
    return result;
  }

  async function run(button, action) {
    if (button.disabled) return;
    button.disabled = true;
    message.textContent = '';
    try { await action(); }
    catch (error) { message.textContent = error.message; }
    finally { button.disabled = false; }
  }

  search.addEventListener('submit', (event) => {
    event.preventDefault();
    run(search.querySelector('button'), async () => {
      results.replaceChildren();
      fields.hidden = true;
      const params = new URLSearchParams({progress, q: search.elements.q.value.trim()});
      const {items} = await request('/search?' + params);
      if (!items.length) {
        results.append(el('p', '未找到匹配的进展。可以输入另一条进展的完整编号。'));
        return;
      }
      for (const item of items) {
        const label = el('label');
        label.className = 'desk-row';
        const radio = el('input');
        radio.name = 'from_key';
        radio.value = item.key;
        radio.type = 'radio';
        radio.required = true;
        label.append(radio, document.createTextNode(item.title + ' · ' + item.day));
        results.append(label);
      }
      fields.hidden = false;
    });
  });

  proposal.addEventListener('submit', event => {
    event.preventDefault();
    run(proposal.querySelector('button'), async () => {
      await request('', {to_key: progress, ...Object.fromEntries(new FormData(proposal))});
      location.reload();
    });
  });

  function review(id, decision, payload = {}) {
    return request('/' + encodeURIComponent(id) + '/review', {progress_key: progress, decision, ...payload});
  }

  async function showEvidence(card) {
    const box = card.querySelector('.evidence-panel');
    const {items} = await request('/' + encodeURIComponent(card.dataset.id) + '/evidence?' +
                                  new URLSearchParams({progress}));
    box.replaceChildren();
    if (!items.length) {
      box.append(el('p', '两端均缺少可核对的归档原文版本。取得并关联原文后，可在此确认关系。'));
      return;
    }
    const form = el('form');
    const label = el('label', '原文版本');
    const select = el('select');
    select.setAttribute('aria-label', '原文版本');
    for (const item of items) select.add(new Option(item.title + ' · r' + item.revision, String(select.length)));
    label.append(select);
    const link = el('a', '查看所选归档原文');
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    const quoteLabel = el('label', '支持关系的引文');
    const quote = el('textarea');
    quote.required = true;
    quote.maxLength = 2000;
    quoteLabel.append(quote);
    const confirm = el('button', '确认关系');
    confirm.type = 'submit';
    form.append(label, link, quoteLabel, confirm);
    box.append(form);
    const update = () => {
      const item = items[select.selectedIndex];
      link.href = '/articles/' + encodeURIComponent(item.article_key) + '?revision=' + item.revision;
      quote.value = '';
    };
    select.addEventListener('change', update);
    update();
    form.addEventListener('submit', event => {
      event.preventDefault();
      run(confirm, async () => {
        const item = items[select.selectedIndex];
        await review(card.dataset.id, 'confirm', {article_key: item.article_key, revision: item.revision,
                                                 quote: quote.value});
        location.reload();
      });
    });
  }

  root.addEventListener('click', event => {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    const action = button.dataset.action;
    const card = button.closest('.relation-item');
    if (action === 'evidence') {
      run(button, () => showEvidence(card));
    } else if (action === 'import') {
      run(button, async () => {
        await request('/import', {to_key: progress, case_key: button.dataset.case, node_key: button.dataset.node});
        location.reload();
      });
    } else if (action === 'reject' || action === 'revoke') {
      if (!window.confirm(action === 'reject' ? '驳回这条待核关系？' : '撤销这条关系的人工确认？')) return;
      run(button, async () => {
        await review(card.dataset.id, action);
        location.reload();
      });
    }
  });
})();
