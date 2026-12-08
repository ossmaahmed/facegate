/* Dashboard: live numbers without reloading, and account changes that can be undone.

   Every refresh rewrites the same regions the server rendered, so the first paint
   and the polled paint cannot drift apart. A failed refresh says so instead of
   leaving a stale "Updated just now" on screen. */
(function () {
  const { getJSON, postJSON, esc } = window.FaceGate;

  const REFRESH_MS = 30000;
  const TICK_MS = 1000;
  const TOAST_MS = 8000;

  const dateInput = document.getElementById('date');
  const statsEl = document.getElementById('stats');
  const logBody = document.getElementById('log-body');
  const feedEl = document.getElementById('feed');
  const empList = document.getElementById('employee-list');
  const statusEl = document.getElementById('status-rows');
  const updatedEl = document.getElementById('updated');
  const rowCountEl = document.getElementById('row-count');
  const toast = document.getElementById('toast');
  const toastText = document.getElementById('toast-text');
  const toastUndo = document.getElementById('toast-undo');

  const day = (dateInput && dateInput.value) || new Date().toISOString().slice(0, 10);
  let isToday = true;
  let lastSync = Date.now();
  let refreshFailed = false;
  let lastPayload = null;
  let toastTimer = null;
  let undoAction = null;

  const ICONS = {
    ok: '<path d="M4 12l5 5L20 6"/>',
    warn: '<circle cx="12" cy="12" r="9"/><path d="M12 8v4M12 16h.01"/>',
    brand: '<path d="M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7l8-4z"/>',
    plain: '<path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4M16 17l5-5-5-5M21 12H9"/>',
  };

  function statusBadge(row) {
    if (!row.active) return '<span class="badge badge-muted"><span class="dot"></span>Disabled</span>';
    if (row.inside && isToday) return '<span class="badge badge-ok"><span class="dot"></span>In</span>';
    if (row.inside) return '<span class="badge badge-warn"><span class="dot"></span>No check-out</span>';
    if (row.records) return '<span class="badge badge-out"><span class="dot"></span>Out</span>';
    return '<span class="badge badge-warn"><span class="dot"></span>Absent</span>';
  }

  function cell(value) {
    return value ? esc(value) : '<span class="muted">&mdash;</span>';
  }

  function renderLog(rows) {
    if (!rows.length) {
      logBody.innerHTML = '<tr><td colspan="6" class="empty">No employees yet. <a href="/enroll">Add the first one</a>.</td></tr>';
      if (rowCountEl) rowCountEl.textContent = '0 employees';
      return;
    }
    logBody.innerHTML = rows.map((row) => {
      const late = row.late
        ? '<span class="who-tag">Late ' + Number(row.late_minutes || 0) + 'm</span>'
        : '';
      return '<tr data-employee="' + Number(row.employee_id) + '">'
        + '<td><div class="who"><span class="avatar">' + esc(row.initials) + '</span>'
        + '<span class="who-name">' + esc(row.name) + '</span>' + late + '</div></td>'
        + '<td>' + statusBadge(row) + '</td>'
        + '<td class="mono t">' + cell(row.check_in) + '</td>'
        + '<td class="break-cell">' + cell(row.break_label) + '</td>'
        + '<td class="mono t">' + cell(row.check_out) + '</td>'
        + '<td class="mono t">' + cell(row.net) + '</td>'
        + '</tr>';
    }).join('');
    if (rowCountEl) {
      rowCountEl.textContent = rows.length + (rows.length === 1 ? ' employee' : ' employees');
    }
  }

  function renderFeed(items) {
    if (!items || !items.length) {
      feedEl.innerHTML = '<div class="feed-empty">Nothing has happened on this day yet.</div>';
      return;
    }
    feedEl.innerHTML = items.map((item) => {
      const tone = ICONS[item.tone] ? item.tone : 'plain';
      return '<div class="feed-item">'
        + '<span class="feed-icon ' + tone + '"><svg viewBox="0 0 24 24">' + ICONS[tone] + '</svg></span>'
        + '<div class="feed-text"><b>' + esc(item.name) + '</b> ' + esc(item.action) + '</div>'
        + '<div class="spacer"></div>'
        + '<div class="feed-time">' + esc(item.time) + '</div>'
        + '</div>';
    }).join('');
  }

  function renderStatus(status) {
    if (!status || !statusEl) return;
    const rows = {
      face: status.face ? ['Operational', false] : ['Unreachable', true],
      database: status.database ? ['Operational', false] : ['Unreachable', true],
      scans: [String(status.scans) + (status.last_scan ? ' \u00b7 last ' + status.last_scan : ''), null],
    };
    Object.keys(rows).forEach((key) => {
      const el = statusEl.querySelector('[data-status="' + key + '"]');
      if (!el) return;
      const label = rows[key][0];
      const warn = rows[key][1];
      el.textContent = label;
      el.classList.toggle('warn', warn === true);
      const dot = el.parentElement.querySelector('.dot');
      if (dot && warn !== null) {
        dot.classList.toggle('dot-ok', warn === false);
        dot.classList.toggle('dot-danger', warn === true);
      }
    });
  }

  function renderStats(totals) {
    if (!statsEl || !totals) return;
    Object.keys(totals).forEach((key) => {
      // The same total can appear twice (headcount in the card and in its foot),
      // so every match is updated.
      statsEl.querySelectorAll('[data-stat="' + key + '"]').forEach((el) => {
        el.textContent = totals[key];
      });
    });
  }

  function applyEmployee(id, active) {
    const row = empList && empList.querySelector('[data-id="' + id + '"]');
    if (!row) return;
    row.dataset.active = active ? '1' : '0';
    const badge = row.querySelector('[data-state]');
    if (badge) {
      badge.className = 'badge ' + (active ? 'badge-ok' : 'badge-muted');
      badge.innerHTML = '<span class="dot"></span>' + (active ? 'Active' : 'Disabled');
    }
    const btn = row.querySelector('[data-toggle]');
    if (btn) {
      btn.dataset.active = active ? '1' : '0';
      btn.textContent = active ? 'Disable' : 'Enable';
    }
  }

  function hideToast() {
    if (!toast) return;
    toast.hidden = true;
    undoAction = null;
    if (toastTimer) { clearTimeout(toastTimer); toastTimer = null; }
  }

  function showToast(message, undo, isError) {
    if (!toast) return;
    toastText.textContent = message;
    toast.classList.toggle('error', !!isError);
    undoAction = undo || null;
    toastUndo.hidden = !undo;
    toast.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, TOAST_MS);
  }

  async function setActive(id, active, name, button) {
    if (button) button.disabled = true;
    const action = active ? 'activate' : 'deactivate';
    try {
      const res = await postJSON('/api/employees/' + id + '/' + action, {});
      if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
      if (!res.ok) {
        showToast('Could not ' + action + ' ' + name + '.', null, true);
        return;
      }
      applyEmployee(id, active);
      showToast((active ? 'Enabled ' : 'Disabled ') + name, () => setActive(id, !active, name, null));
      refresh();
    } catch (err) {
      showToast('Network error. ' + name + ' was not changed.', null, true);
    } finally {
      if (button) button.disabled = false;
    }
  }

  function tickUpdated() {
    if (!updatedEl) return;
    if (refreshFailed) {
      updatedEl.textContent = 'Could not refresh - retrying';
      updatedEl.classList.add('stale');
      return;
    }
    updatedEl.classList.remove('stale');
    const seconds = Math.max(0, Math.round((Date.now() - lastSync) / 1000));
    if (seconds < 5) updatedEl.textContent = 'Updated just now';
    else if (seconds < 60) updatedEl.textContent = 'Updated ' + seconds + 's ago';
    else if (seconds < 120) updatedEl.textContent = 'Updated 1 min ago';
    else updatedEl.textContent = 'Updated ' + Math.round(seconds / 60) + ' min ago';
  }

  async function refresh() {
    try {
      const res = await getJSON('/api/admin/summary?date=' + encodeURIComponent(day));
      if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
      if (!res.ok) throw new Error('summary ' + res.status);
      const summary = res.data;
      const payload = JSON.stringify(summary);
      isToday = summary.is_today !== false;
      lastSync = Date.now();
      refreshFailed = false;
      if (payload === lastPayload) return;
      lastPayload = payload;
      renderStats(summary.totals);
      renderLog(summary.per_employee || []);
      renderFeed(summary.activity);
      renderStatus(summary.status);
    } catch (err) {
      refreshFailed = true;
    }
  }

  if (dateInput) {
    dateInput.addEventListener('change', () => {
      if (!dateInput.value) return;
      window.location = '/admin?date=' + encodeURIComponent(dateInput.value);
    });
  }

  if (empList) {
    empList.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-toggle]');
      if (!btn || btn.disabled) return;
      const active = btn.dataset.active === '1';
      setActive(btn.dataset.toggle, !active, btn.dataset.name || 'that employee', btn);
    });
  }

  if (toastUndo) {
    toastUndo.addEventListener('click', () => {
      const action = undoAction;
      hideToast();
      if (action) action();
    });
  }

  setInterval(refresh, REFRESH_MS);
  setInterval(tickUpdated, TICK_MS);
  tickUpdated();
  refresh();
})();
