document.querySelectorAll('[data-deactivate]').forEach((btn) => {
  btn.addEventListener('click', async () => {
    if (!confirm('Deactivate ' + btn.dataset.name + '? They will no longer be recognised.')) return;
    const r = await postJSON('/api/employees/' + btn.dataset.deactivate + '/deactivate');
    if (r.ok) { window.location.reload(); } else { alert('Could not deactivate.'); }
  });
});
