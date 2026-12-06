/* Dashboard: refresh the live numbers without reloading the page. */
(function () {
  const { getJSON, esc } = window.FaceGate;

  const REFRESH_MS = 30000;
  const dateInput = document.getElementById('date');
  const updatedEl = document.getElementById('updated');
  const statsEl = document.getElementById('stats');
  const insideEl = document.getElementById('people-inside');
  const lateEl = document.getElementById('people-late');
  const logBody = document.getElementById('log-body');

  const day = (dateInput && dateInput.value) || new Date().toISOString().slice(0, 10);
  let lastSync = Date.now();
  let lastPayload = null;

  function personRow(person, metaText) {
    return '<li><span class="avatar" style="--h: ' + Number(person.hue) + '">' + esc(person.initials) + '</span>'
      + '<span class="person-name">' + esc(person.name) + '</span>'
      + '<span class="person-meta">' + esc(metaText) + '</span></li>';
  }

  function renderPeople(el, items, metaKey, metaPrefix, emptyText) {
    if (!items.length) {
      el.innerHTML = '<li class="empty">' + esc(emptyText) + '</li>';
      return;
    }
    el.innerHTML = items.map((p) => personRow(p, metaPrefix + ' ' + p[metaKey])).join('');
  }

  function statusBadge(row) {
    if (!row.active) return '<span class="badge badge-muted">Disabled</span>';
    if (row.inside) return '<span class="badge badge-ok">In</span>';
    if (row.records) return '<span class="badge badge-out">Out</span>';
    return '<span class="badge badge-warn">Absent</span>';
  }

  function renderLog(rows) {
    if (!rows.length) {
      logBody.innerHTML = '<tr><td colspan="6" class="empty">No employees yet. <a href="/enroll">Add the first one</a>.</td></tr>';
      return;
    }
    logBody.innerHTML = rows.map((row) => {
      const lastEvent = row.last_event
        ? (row.last_event === 'check_in' ? 'Check-in' : 'Check-out') + ' <span class="mono">' + esc(row.last_time) + '</span>'
        : '—';
      const chips = row.events.map((event) => {
        const cls = event.kind === 'check_in' ? 'chip-in' : 'chip-out';
        const label = event.kind === 'check_in' ? 'in' : 'out';
        return '<span class="chip ' + cls + '">' + label + ' ' + esc(event.time) + '</span>';
      }).join('');
      return '<tr>'
        + '<td><span class="avatar" style="--h: ' + Number(row.hue) + '">' + esc(row.initials) + '</span> '
        + '<span class="person-name">' + esc(row.name) + '</span></td>'
        + '<td>' + statusBadge(row) + '</td>'
        + '<td class="mono">' + esc(row.first_check_in || '—') + '</td>'
        + '<td>' + lastEvent + '</td>'
        + '<td class="mono">' + Number(row.records) + '</td>'
        + '<td class="timeline">' + chips + '</td>'
        + '</tr>';
    }).join('');
  }

  function render(summary) {
    const totals = summary.totals || {};
    Object.keys(totals).forEach((key) => {
      const el = statsEl.querySelector('[data-stat="' + key + '"]');
      if (el) el.textContent = totals[key];
    });
    renderPeople(insideEl, summary.in_now || [], 'since', 'since', 'Nobody is checked in.');
    renderPeople(lateEl, summary.late || [], 'arrived', 'arrived', 'No late arrivals.');
    renderLog(summary.per_employee || []);
  }

  async function refresh() {
    try {
      const res = await getJSON('/api/admin/summary?date=' + encodeURIComponent(day));
      if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
      if (!res.ok) return;
      const payload = JSON.stringify(res.data);
      lastSync = Date.now();
      if (payload === lastPayload) return;
      lastPayload = payload;
      render(res.data);
    } catch (err) {
      /* a missed refresh is not worth a visible error */
    }
  }

  function tickUpdated() {
    if (!updatedEl) return;
    const seconds = Math.round((Date.now() - lastSync) / 1000);
    if (seconds < 45) updatedEl.textContent = 'Updated just now';
    else if (seconds < 90) updatedEl.textContent = 'Updated a minute ago';
    else updatedEl.textContent = 'Updated ' + Math.round(seconds / 60) + ' min ago';
  }

  if (dateInput) {
    dateInput.addEventListener('change', () => {
      window.location = '/admin?date=' + encodeURIComponent(dateInput.value);
    });
  }

  document.querySelectorAll('[data-toggle]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const isActive = btn.dataset.active === '1';
      const name = btn.dataset.name || 'this employee';
      const verb = isActive ? 'Disable' : 'Enable';
      if (!window.confirm(verb + ' ' + name + '?' + (isActive ? ' They will not be recognised at the kiosk.' : ''))) return;
      btn.disabled = true;
      const action = isActive ? 'deactivate' : 'activate';
      try {
        const res = await window.FaceGate.postJSON('/api/employees/' + btn.dataset.toggle + '/' + action, {});
        if (res.ok) window.location.reload();
        else window.alert('Could not ' + action + ' that employee.');
      } catch (err) {
        window.alert('Network error. Please try again.');
      } finally {
        btn.disabled = false;
      }
    });
  });

  setInterval(refresh, REFRESH_MS);
  setInterval(tickUpdated, 10000);
  tickUpdated();
  refresh();
})();
