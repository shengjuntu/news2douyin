'use strict';
for (const button of document.querySelectorAll('[data-case-action]')) {
  button.addEventListener('click', async () => {
    const {caseId, caseVersion, caseAction, caseReturn} = button.dataset;
    const message = document.getElementById('research-message') || document.getElementById('work-message');
    if (caseAction === 'purge' &&
        !window.confirm('永久删除这项研究及其报告、证据快照和执行记录？此操作无法撤销。')) return;
    button.disabled = true;
    message.textContent = '';
    try {
      const response = await fetch('/api/research/cases/' + encodeURIComponent(caseId) + '/archive', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: caseAction, version: Number(caseVersion)})
      });
      if (!response.ok) {
        const data = await response.json();
        throw Error(typeof data.detail === 'string' ? data.detail : '操作未完成，请刷新后重试。');
      }
      if (caseReturn) location.assign('/workbench?view=research');
      else location.reload();
    } catch (error) {
      message.textContent = error.message;
      button.disabled = false;
    }
  });
}
