'use strict';
(() => {
  const page = document.getElementById('world-brief');
  const generator = document.getElementById('brief-generate');
  const message = document.getElementById('brief-status');
  const labels = { queued: '已排队，可以离开页面。', running: '正在后台整理进展和来源。' };
  generator.addEventListener('submit', () => {
    generator.querySelector('button').disabled = true;
    message.textContent = '正在提交后台任务…';
  });

  async function poll() {
    if (document.hidden) {
      setTimeout(poll, 8000);
      return;
    }
    try {
      const query = new URLSearchParams({ day: page.dataset.day });
      const response = await fetch('/api/radar/world/brief/status?' + query);
      if (response.ok) {
        const job = await response.json();
        if (job.state === 'ready' || job.state === 'failed') {
          location.reload();
          return;
        }
        message.textContent = job.error || labels[job.state] || '';
      }
    } catch {
      // Keep the published edition readable and retry on a transient connection error.
    }
    setTimeout(poll, 5000);
  }

  if (page.dataset.poll === '1') setTimeout(poll, 3000);
})();
