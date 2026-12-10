/* Schedule screen: seven weekday rows, one save, and a visible unsaved state. */
(function () {
  // A time is typed as HH:MM by hand. The native time control follows the browser locale
  // and printed 03:30 PM, so every time field in the app is plain 24-hour text.
  function normalizeTimeField(el) {
    if (!el) return;
    const m = String(el.value || '').trim().match(/^(\d{1,2}):?(\d{2})?$/);
    if (!m) return;
    const h = Math.min(23, parseInt(m[1], 10));
    const mm = Math.min(59, parseInt(m[2] || '0', 10));
    el.value = String(h).padStart(2, '0') + ':' + String(mm).padStart(2, '0');
  }

  document.addEventListener('blur', (event) => {
    const el = event.target;
    if (!el || !el.matches) return;
    if (el.matches('[data-field="shift_start"], [data-field="shift_end"], [data-field="break_start"], [data-field="break_end"], [data-fix-time], #leave-at')) {
      normalizeTimeField(el);
    }
  }, true);

  const { postJSON } = window.FaceGate;

  const table = document.getElementById('schedule-table');
  const saveBtn = document.getElementById('save');
  const discardBtn = document.getElementById('discard');
  const unsaved = document.getElementById('unsaved');
  const copyBtn = document.getElementById('copy-monday');
  const graceInput = document.getElementById('grace');
  const graceExample = document.getElementById('grace-example');
  const toast = document.getElementById('toast');
  const toastText = document.getElementById('toast-text');

  if (!table) return;

  let toastTimer = null;
  let initial = snapshot();

  function rows() {
    return Array.from(table.querySelectorAll('tbody tr'));
  }

  function readRow(row) {
    const value = (field) => {
      const el = row.querySelector('[data-field="' + field + '"]');
      if (!el) return '';
      if (el.getAttribute('role') === 'switch') {
        return el.getAttribute('aria-checked') === 'true';
      }
      return el.value || '';
    };
    return {
      weekday: Number(row.dataset.weekday),
      working_day: value('working_day'),
      shift_start: value('shift_start'),
      shift_end: value('shift_end'),
      break_start: value('break_start'),
      break_end: value('break_end'),
    };
  }

  function snapshot() {
    return {
      rows: rows().map(readRow),
      grace: graceInput ? graceInput.value : '',
    };
  }

  function minutes(time) {
    if (!time) return null;
    const parts = time.split(':');
    return Number(parts[0]) * 60 + Number(parts[1]);
  }

  function duration(total) {
    if (total == null || total < 0) return '—';
    const hours = Math.floor(total / 60);
    const rest = total % 60;
    return hours + 'h ' + String(rest).padStart(2, '0') + 'm';
  }

  function paintRow(row) {
    const data = readRow(row);
    const start = minutes(data.shift_start);
    const end = minutes(data.shift_end);
    const bStart = minutes(data.break_start);
    const bEnd = minutes(data.break_end);
    let net = null;
    if (start != null && end != null && end > start) {
      net = end - start;
      if (bStart != null && bEnd != null && bEnd > bStart) net -= bEnd - bStart;
    }
    const cell = row.querySelector('[data-net]');
    if (cell) cell.textContent = data.working_day ? duration(net) : 'Rest day';
    row.classList.toggle('is-rest', !data.working_day);
  }

  function paintGrace() {
    if (!graceExample) return;
    const first = rows()[0];
    const start = first ? minutes(readRow(first).shift_start) : null;
    const grace = Number(graceInput ? graceInput.value : 0) || 0;
    if (start == null) {
      graceExample.textContent = 'Set a shift start to see the cutoff.';
      return;
    }
    const cutoff = start + grace;
    const text = String(Math.floor(cutoff / 60)).padStart(2, '0') + ':' + String(cutoff % 60).padStart(2, '0');
    graceExample.innerHTML = 'Shift starts <b>' + (first ? readRow(first).shift_start : '') +
      '</b> &middot; on time until <b>' + text + '</b>';
  }

  function refreshDirty() {
    const dirty = JSON.stringify(snapshot()) !== JSON.stringify(initial);
    if (saveBtn) saveBtn.disabled = !dirty;
    if (discardBtn) discardBtn.disabled = !dirty;
    if (unsaved) unsaved.hidden = !dirty;
    return dirty;
  }

  function showToast(message, isError) {
    if (!toast) return;
    toastText.textContent = message;
    toast.classList.toggle('error', !!isError);
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 5000);
  }

  function applyRows(payload) {
    (payload || []).forEach((row) => {
      const tr = table.querySelector('tr[data-weekday="' + row.weekday + '"]');
      if (!tr) return;
      ['shift_start', 'shift_end', 'break_start', 'break_end'].forEach((field) => {
        const el = tr.querySelector('[data-field="' + field + '"]');
        if (el) el.value = row[field] || '';
      });
      const toggle = tr.querySelector('[data-field="working_day"]');
      if (toggle) {
        toggle.classList.toggle('off', !row.working_day);
        toggle.setAttribute('aria-checked', row.working_day ? 'true' : 'false');
      }
      paintRow(tr);
    });
  }

  table.addEventListener('input', (event) => {
    const row = event.target.closest('tr');
    if (row) paintRow(row);
    refreshDirty();
  });

  table.addEventListener('click', (event) => {
    const toggle = event.target.closest('[data-field="working_day"]');
    if (!toggle) return;
    const next = toggle.getAttribute('aria-checked') !== 'true';
    toggle.setAttribute('aria-checked', next ? 'true' : 'false');
    toggle.classList.toggle('off', !next);
    const row = toggle.closest('tr');
    if (row) paintRow(row);
    refreshDirty();
  });

  if (graceInput) {
    graceInput.addEventListener('input', () => { paintGrace(); refreshDirty(); });
  }

  if (copyBtn) {
    copyBtn.addEventListener('click', () => {
      const all = rows();
      if (!all.length) return;
      const monday = readRow(all[0]);
      all.slice(1).forEach((row) => {
        ['shift_start', 'shift_end', 'break_start', 'break_end'].forEach((field) => {
          const el = row.querySelector('[data-field="' + field + '"]');
          if (el) el.value = monday[field];
        });
        const toggle = row.querySelector('[data-field="working_day"]');
        if (toggle) {
          toggle.setAttribute('aria-checked', monday.working_day ? 'true' : 'false');
          toggle.classList.toggle('off', !monday.working_day);
        }
        paintRow(row);
      });
      refreshDirty();
      showToast('Monday copied to every day. Save to keep it.');
    });
  }

  if (discardBtn) {
    discardBtn.addEventListener('click', () => {
      applyRows(initial.rows);
      if (graceInput) graceInput.value = initial.grace;
      paintGrace();
      refreshDirty();
    });
  }

  if (saveBtn) {
    saveBtn.addEventListener('click', async () => {
      const payload = snapshot();
      saveBtn.disabled = true;
      try {
        const res = await postJSON('/api/schedule', {
          rows: payload.rows,
          grace_minutes: Number(payload.grace) || 0,
        });
        if (res.status === 401) { window.location = '/admin/login?next=/schedule'; return; }
        if (!res.ok) {
          const problems = (res.data && res.data.problems) || [];
          showToast(problems.length ? problems.join(' ') : 'That schedule could not be saved.', true);
          saveBtn.disabled = false;
          return;
        }
        applyRows(res.data.rows);
        initial = snapshot();
        refreshDirty();
        showToast('Saved. The next check-in uses these hours.');
      } catch (err) {
        showToast('Network error. Nothing was saved.', true);
        saveBtn.disabled = false;
      }
    });
  }

  window.addEventListener('beforeunload', (event) => {
    if (!refreshDirty()) return undefined;
    event.preventDefault();
    event.returnValue = '';
    return '';
  });

  rows().forEach(paintRow);
  paintGrace();
  refreshDirty();
})();
