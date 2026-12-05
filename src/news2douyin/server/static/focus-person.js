const form = document.getElementById('person-profile-form');
form?.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = form.querySelector('button');
  const status = document.getElementById('person-profile-status');
  button.disabled = true;
  try {
    const payload = JSON.parse(document.getElementById('person-profile-json').value);
    const response = await fetch(form.dataset.endpoint, {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      const {detail} = await response.json();
      throw new Error(Array.isArray(detail) ? detail.map(item => item.msg).join('；') : detail);
    }
    location.reload();
  } catch (error) {
    status.textContent = error.message;
    button.disabled = false;
  }
});
