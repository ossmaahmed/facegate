/* Dashboard: live numbers without reloading, and account changes that can be undone.

   Every refresh rewrites the same regions the server rendered, so the first paint
   and the polled paint cannot drift apart. A failed refresh says so instead of
   leaving a stale "Updated just now" on screen. */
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

  const { getJSON, postJSON, esc, startCamera, captureFrame, fileToScaledB64 } = window.FaceGate;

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
  const notifEl = document.getElementById('notifications');
  const notifCount = document.getElementById('notif-count');
  const leaveList = document.getElementById('leave-requests');
  const leaveCount = document.getElementById('leave-count');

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
  const BELL = '<path d="M18 8a6 6 0 10-12 0c0 7-3 8-3 8h18s-3-1-3-8"/><path d="M13.7 21a2 2 0 01-3.4 0"/>';

  // A day that broke a rule carries a flag from the server; the manager sees it next to
  // the status instead of having to open the day. A day the app closed already says so in
  // its status, so the flag is not repeated beside it.
  function statusBadge(row) {
    return statusChip(row) + (row.flag && !row.auto_closed
      ? ' <span class="badge badge-warn" title="' + row.flag + '"><span class="dot"></span>Flag</span>'
      : '');
  }

  function statusChip(row) {
    if (!row.active) return '<span class="badge badge-muted"><span class="dot"></span>Disabled</span>';
    // Before the account existed the person was not absent, they were not here yet.
    if (row.not_started) return '<span class="badge badge-muted"><span class="dot"></span>Not yet started</span>';
    if (row.on_leave) return '<span class="badge badge-leave"><span class="dot"></span>On leave</span>';
    if (row.on_break) return '<span class="badge badge-info"><span class="dot"></span>On break</span>';
    // The app ended this day itself because nobody checked out, and the row says so
    // instead of reading like a check-out the person made.
    if (row.auto_closed) return '<span class="badge badge-warn"><span class="dot"></span>Closed automatically</span>';
    if (row.inside && isToday) return '<span class="badge badge-ok"><span class="dot"></span>In</span>';
    if (row.inside) return '<span class="badge badge-warn"><span class="dot"></span>No check-out</span>';
    if (row.records) return '<span class="badge badge-out"><span class="dot"></span>Out</span>';
    // The day has not reached check-in yet: nobody is absent before their shift starts.
    if (row.waiting) return '<span class="badge badge-muted"><span class="dot"></span>Not started</span>';
    if (row.rest_day) return '<span class="badge badge-muted"><span class="dot"></span>Rest day</span>';
    // Absent is red here too, so the day table and the week grid say the same thing.
    return '<span class="badge badge-danger"><span class="dot"></span>Absent</span>';
  }

  function cell(value) {
    return value ? esc(value) : '<span class="muted">&mdash;</span>';
  }

  function renderLog(rows) {
    if (!rows.length) {
      logBody.innerHTML = '<tr><td colspan="7" class="empty">No employees yet. <a href="/enroll">Add the first one</a>.</td></tr>';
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
        + '<td class="break-cell">' + cell(row.break_text) + '</td>'
        + '<td class="mono t">' + cell(row.check_out) + '</td>'
        + '<td class="mono t">' + cell(row.net) + '</td>'
        + '<td class="mono t">' + cell(row.overtime) + '</td>'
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

  function renderNotifications(items) {
    if (!notifEl) return;
    const list = items || [];
    if (notifCount) {
      notifCount.textContent = String(list.length);
      notifCount.hidden = !list.length;
    }
    if (!list.length) {
      notifEl.innerHTML = '<div class="feed-empty">Nothing needs your attention.</div>';
      return;
    }
    notifEl.innerHTML = list.map((note) => {
      const tone = ICONS[note.tone] ? note.tone : 'warn';
      return '<div class="feed-item">'
        + '<span class="feed-icon ' + tone + '"><svg viewBox="0 0 24 24">' + BELL + '</svg></span>'
        + '<div class="feed-text"><b>' + esc(note.title) + '</b>'
        + '<div class="feed-sub">' + esc(note.detail) + '</div></div>'
        + '<div class="spacer"></div>'
        + '<div class="feed-time">' + esc(note.time || '') + '</div>'
        + '</div>';
    }).join('');
  }

  function renderLeave(rows) {
    if (!leaveList) return;
    const list = rows || [];
    if (leaveCount) leaveCount.textContent = list.length + (list.length === 1 ? ' waiting' : ' waiting');
    if (!list.length) {
      leaveList.innerHTML = '<div class="feed-empty">No requests waiting.</div>';
      return;
    }
    leaveList.innerHTML = list.map((req) => '<div class="leave-item" data-leave="' + Number(req.id) + '">'
      + '<span class="avatar">' + esc(req.initials) + '</span>'
      + '<div class="leave-id"><div class="n">' + esc(req.name) + '</div>'
      + '<div class="leave-meta">' + esc(req.short_label || req.day_label) + (req.note ? ' \u00b7 ' + esc(req.note) : '') + '</div></div>'
      + '<div class="leave-actions">'
      + '<button class="btn btn-sm" type="button" data-approve="' + Number(req.id) + '">Approve</button>'
      + '<button class="btn btn-2 btn-sm" type="button" data-reject="' + Number(req.id) + '">Reject</button>'
      + '</div>'
      + '</div>').join('');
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
      // A count of one says "employee", not "1 employees".
      statsEl.querySelectorAll('[data-stat-word="' + key + '"]').forEach((el) => {
        const word = el.dataset.statWord || '';
        el.textContent = totals[key] === 1 ? word.replace(/s$/, '') : word.replace(/s?$/, 's');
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
    // Week mode renders no day table and no date box, and does not poll: the week card
    // never claims to be live, so there is nothing here to repaint.
    if (!logBody || !dateInput) return;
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
      renderNotifications(summary.notifications);
      renderLeave(summary.leave_requests);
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

  if (leaveList) {
    leaveList.addEventListener('click', async (event) => {
      const approve = event.target.closest('[data-approve]');
      const reject = event.target.closest('[data-reject]');
      const btn = approve || reject;
      if (!btn || btn.disabled) return;
      const id = approve ? approve.dataset.approve : reject.dataset.reject;
      const decision = approve ? 'approve' : 'reject';
      btn.disabled = true;
      try {
        const res = await postJSON('/api/leave/' + id + '/decide', { decision: decision });
        if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
        if (!res.ok) {
          showToast('Could not save that answer.', null, true);
          btn.disabled = false;
          return;
        }
        showToast(res.data.message || 'Saved.');
        lastPayload = null;
        refresh();
      } catch (err) {
        showToast('Network error. Nothing changed.', null, true);
        btn.disabled = false;
      }
    });
  }

  /* The two fix lists are drawn by the server, so the card is re-read after an answer:
     the request leaves "waiting" and appears under "Answered" without a page reload. */
  async function reloadFixCards() {
    try {
      const res = await fetch(window.location.pathname + window.location.search,
        { credentials: 'same-origin', cache: 'no-store' });
      if (!res.ok) return;
      const doc = new DOMParser().parseFromString(await res.text(), 'text/html');
      const freshList = doc.getElementById('fix-requests');
      const freshDecided = doc.getElementById('fix-decided');
      const freshCount = doc.getElementById('fix-count');
      const decidedEl = document.getElementById('fix-decided');
      if (freshList && fixList) fixList.innerHTML = freshList.innerHTML;
      if (freshDecided && decidedEl) decidedEl.innerHTML = freshDecided.innerHTML;
      if (freshCount && fixCount) fixCount.textContent = freshCount.textContent;
    } catch (err) {
      /* The message already says the answer was saved; the lists catch up on the next load. */
    }
  }

  /* Punch fixes: the owner answers what the employee asked for. Approving writes a
     correction and keeps the original punch on the record. */
  const fixList = document.getElementById('fix-requests');
  const earlyList = document.getElementById('early-leave-requests');
  const fixCount = document.getElementById('fix-count');
  const fixMsg = document.getElementById('fix-msg');

  function fixSay(text) { if (fixMsg) fixMsg.textContent = text || ''; }

  // Approving a leaving-early request writes nothing to the punches: the person still
  // checks out at the kiosk, and the yes is what lets that check-out pass quietly.
  [fixList, earlyList].filter(Boolean).forEach((list) => list.addEventListener('click', handleFixClick));

  async function handleFixClick(event) {
    {
      const approve = event.target.closest('[data-fix-approve]');
      const reject = event.target.closest('[data-fix-reject]');
      const btn = approve || reject;
      if (!btn || btn.disabled) return;
      const item = btn.closest('[data-fix-request]');
      const id = approve ? approve.dataset.fixApprove : reject.dataset.fixReject;
      const kindEl = item ? item.querySelector('[data-fix-kind]') : null;
      const timeEl = item ? item.querySelector('[data-fix-time]') : null;
      btn.disabled = true;
      try {
        const res = await postJSON('/api/fix/' + id + '/decide', {
          approve: !!approve,
          kind: kindEl ? kindEl.value : '',
          time: timeEl ? timeEl.value : '',
        });
        if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
        const data = (res && res.data) || {};
        if (!res.ok || !data.ok) {
          fixSay(data.message || 'That answer could not be saved.');
          btn.disabled = false;
          return;
        }
        fixSay(data.message || 'Saved.');
        lastPayload = null;
        refresh();
        reloadFixCards();
      } catch (err) {
        fixSay('Network error. Nothing changed.');
        btn.disabled = false;
      }
    }
  }

  if (empList) {
    empList.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-toggle]');
      if (!btn || btn.disabled) return;
      const active = btn.dataset.active === '1';
      setActive(btn.dataset.toggle, !active, btn.dataset.name || 'that employee', btn);
    });
  }

  // A new password is shown once, in a dialog that stays until it is copied.
  const modal = document.getElementById('pw-modal');
  const modalName = document.getElementById('pw-name');
  const modalUsername = document.getElementById('pw-username');
  const modalValue = document.getElementById('pw-value');
  const modalCopy = document.getElementById('pw-copy');
  const modalCopyUser = document.getElementById('pw-copy-user');
  const modalWarn = document.getElementById('pw-warn');
  const modalClose = document.getElementById('pw-close');
  const modalDone = document.getElementById('pw-done');

  function closeModal() {
    if (modal) modal.hidden = true;
    if (modalValue) modalValue.textContent = '';
  }

  function openModal(data) {
    if (!modal) return;
    modalName.textContent = data.name || '';
    modalUsername.textContent = data.username || 'no username yet';
    modalValue.textContent = data.password || '';
    if (modalWarn) {
      const disabled = data.active === false;
      modalWarn.textContent = disabled
        ? 'This account is disabled, so this password will not sign in until you enable it.'
        : '';
      modalWarn.hidden = !disabled;
    }
    modalCopy.textContent = 'Copy';
    if (modalCopyUser) modalCopyUser.textContent = 'Copy';
    modal.hidden = false;
    modalCopy.focus();
  }

  // Copy what sits next to the button. Without clipboard access the text is selected
  // instead, so the keyboard can finish the job rather than a silent no-op.
  async function copyFrom(btn, source) {
    const text = (source && source.textContent) || '';
    try {
      await navigator.clipboard.writeText(text);
      btn.textContent = 'Copied';
      setTimeout(() => { btn.textContent = 'Copy'; }, 1800);
    } catch (err) {
      const range = document.createRange();
      range.selectNodeContents(source);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      btn.textContent = 'Press Ctrl+C';
    }
  }

  if (modalCopy) modalCopy.addEventListener('click', () => copyFrom(modalCopy, modalValue));
  if (modalCopyUser) modalCopyUser.addEventListener('click', () => copyFrom(modalCopyUser, modalUsername));
  if (modalClose) modalClose.addEventListener('click', closeModal);
  if (modalDone) modalDone.addEventListener('click', closeModal);
  if (modal) {
    modal.addEventListener('click', (event) => {
      if (event.target === modal) closeModal();
    });
  }

  if (empList) {
    empList.addEventListener('click', async (event) => {
      const btn = event.target.closest('[data-reset]');
      if (!btn || btn.disabled) return;
      btn.disabled = true;
      try {
        const res = await postJSON('/api/employees/' + btn.dataset.reset + '/reset-password', {});
        if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
        if (!res.ok) {
          showToast('Could not reset that password.', null, true);
          return;
        }
        openModal(res.data);
      } catch (err) {
        showToast('Network error. No new password was made.', null, true);
      } finally {
        btn.disabled = false;
      }
    });
  }

  // Rename and delete sit on each row of the Employees list.
  if (empList) {
    empList.addEventListener('click', async (event) => {
      const rename = event.target.closest('[data-rename]');
      if (rename) {
        const person = rename.closest('.person');
        const nameEl = person && person.querySelector('.n');
        if (!nameEl || person.querySelector('[data-rename-input]')) return;
        const input = document.createElement('input');
        input.className = 'input input-xs';
        input.setAttribute('data-rename-input', '1');
        input.value = rename.dataset.name || nameEl.textContent;
        nameEl.replaceWith(input);
        input.focus();
        input.select();
        let sent = false;
        const save = async () => {
          if (sent) return;
          const name = input.value.trim();
          if (!name || name === (rename.dataset.name || '')) { window.location.reload(); return; }
          sent = true;
          input.disabled = true;
          try {
            const res = await postJSON('/api/employees/' + rename.dataset.rename + '/rename', { name: name });
            if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
            if (!res.ok) {
              showToast('Could not rename that employee.', null, true);
              input.disabled = false;
              sent = false;
              return;
            }
            window.location.reload();
          } catch (err) {
            showToast('Network error. The name was not changed.', null, true);
            input.disabled = false;
            sent = false;
          }
        };
        input.addEventListener('keydown', (e) => {
          if (e.key === 'Enter') { e.preventDefault(); save(); }
          if (e.key === 'Escape') window.location.reload();
        });
        input.addEventListener('blur', () => { if (!sent) save(); });
        return;
      }

      const del = event.target.closest('[data-delete]');
      if (!del || del.disabled) return;
      if (del.dataset.armed !== '1') {
        // Two clicks: the bin arms itself first, because this cannot be undone here.
        del.dataset.armed = '1';
        del.title = 'Click again to delete';
        showToast('Click the bin again to delete ' + (del.dataset.name || 'that employee')
          + '. Their attendance history stays.', null, false);
        setTimeout(() => {
          if (del.dataset.armed === '1') { del.dataset.armed = '0'; del.title = 'Delete'; }
        }, 5000);
        return;
      }
      del.disabled = true;
      try {
        const res = await postJSON('/api/employees/' + del.dataset.delete + '/delete', {});
        if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
        if (!res.ok) {
          showToast('Could not delete that employee.', null, true);
          del.disabled = false;
          return;
        }
        window.location.reload();
      } catch (err) {
        showToast('Network error. Nothing was deleted.', null, true);
        del.disabled = false;
      }
    });
  }

  if (toastUndo) {
    toastUndo.addEventListener('click', () => {
      const action = undoAction;
      hideToast();
      if (action) action();
    });
  }

  /* The stored face. A photo that caught the wrong face, or a blurred one, is the other
     half of a person being refused at the door, so replacing it must not mean deleting
     the employee and losing their history. */
  const photoModal = document.getElementById('photo-modal');
  const photoName = document.getElementById('photo-name');
  const photoImg = document.getElementById('photo-current');
  const photoEmpty = document.getElementById('photo-empty');
  const photoCaption = document.getElementById('photo-caption');
  const photoVideo = document.getElementById('photo-video');
  const photoStart = document.getElementById('photo-start');
  const photoCapture = document.getElementById('photo-capture');
  const photoFile = document.getElementById('photo-file');
  const photoStatus = document.getElementById('photo-status');
  const photoError = document.getElementById('photo-error');
  const photoSave = document.getElementById('photo-save');
  let photoEmployee = null;
  let photoPending = null;
  let photoStream = null;

  function photoSay(text) { if (photoStatus) photoStatus.textContent = text || ''; }
  function photoFail(text) {
    if (!photoError) return;
    photoError.textContent = text || '';
    photoError.hidden = !text;
  }

  function stopPhotoCamera() {
    if (photoStream) {
      photoStream.getTracks().forEach((track) => track.stop());
      photoStream = null;
    }
    // The element keeps the stream too, and a stream the element still holds is a
    // camera light that stays on.
    if (photoVideo && photoVideo.srcObject) {
      photoVideo.srcObject.getTracks().forEach((track) => track.stop());
      photoVideo.srcObject = null;
    }
    if (photoVideo) photoVideo.hidden = true;
    if (photoStart) photoStart.hidden = false;
    if (photoCapture) photoCapture.hidden = true;
  }

  function showPhotoPreview(imageB64) {
    photoPending = imageB64;
    photoImg.src = 'data:image/jpeg;base64,' + imageB64;
    photoImg.hidden = false;
    photoEmpty.hidden = true;
    photoCaption.textContent = 'New photo, not saved yet';
    photoSave.hidden = false;
    photoFail('');
    photoSay('If this is the right face, save it. Otherwise take another.');
  }

  async function openPhotoModal(id, name) {
    stopPhotoCamera();
    photoEmployee = id;
    photoPending = null;
    photoName.textContent = name || '';
    photoImg.hidden = true;
    photoImg.removeAttribute('src');
    photoEmpty.hidden = false;
    photoEmpty.textContent = 'Loading…';
    photoCaption.textContent = 'Stored face';
    photoSave.hidden = true;
    photoFail('');
    photoSay('');
    photoModal.hidden = false;
    try {
      const res = await fetch('/api/employees/' + id + '/photo', { credentials: 'same-origin' });
      if (res.ok) {
        photoImg.src = URL.createObjectURL(await res.blob());
        photoImg.hidden = false;
        photoEmpty.hidden = true;
      } else {
        photoEmpty.textContent = 'No photo stored yet';
      }
    } catch (err) {
      photoEmpty.textContent = 'No photo stored yet';
    }
  }

  function closePhotoModal() {
    stopPhotoCamera();
    photoModal.hidden = true;
    photoPending = null;
  }

  // Navigating away with the modal open must not leave the camera running.
  window.addEventListener('pagehide', stopPhotoCamera);
  window.addEventListener('beforeunload', stopPhotoCamera);

  if (photoModal) {
    photoModal.addEventListener('click', (event) => {
      if (event.target === photoModal) closePhotoModal();
    });
    document.getElementById('photo-close').addEventListener('click', closePhotoModal);
    document.getElementById('photo-cancel').addEventListener('click', closePhotoModal);

    photoStart.addEventListener('click', async () => {
      photoFail('');
      try {
        photoStream = await startCamera(photoVideo);
        photoVideo.hidden = false;
        photoStart.hidden = true;
        photoCapture.hidden = false;
        photoSay('Camera ready. Take the photo when the face fills the frame.');
      } catch (err) {
        photoFail((err && err.message) || 'Could not open the camera. Upload a photo instead.');
      }
    });

    photoCapture.addEventListener('click', () => {
      try {
        showPhotoPreview(captureFrame(photoVideo, 800, 0.88));
      } catch (err) {
        photoFail((err && err.message) || 'The camera is not ready yet.');
      }
    });

    photoFile.addEventListener('change', async () => {
      const file = photoFile.files && photoFile.files[0];
      photoFile.value = '';
      if (!file) return;
      if (!file.type.startsWith('image/')) {
        photoFail('That file is not an image.');
        return;
      }
      try {
        showPhotoPreview(await fileToScaledB64(file));
      } catch (err) {
        photoFail((err && err.message) || 'Could not read that image.');
      }
    });

    photoSave.addEventListener('click', async () => {
      if (!photoPending || !photoEmployee) return;
      photoSave.disabled = true;
      photoSave.textContent = 'Saving…';
      try {
        const res = await postJSON('/api/employees/' + photoEmployee + '/enroll',
          { image_b64: photoPending });
        if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
        if (!res.ok) {
          photoFail((res.data && res.data.message) || 'That photo could not be saved.');
          return;
        }
        const person = empList && empList.querySelector('.person[data-id="' + photoEmployee + '"]');
        if (person) {
          const old = person.querySelector('.avatar, .avatar-img');
          const img = document.createElement('img');
          img.className = 'avatar-img';
          img.alt = photoName.textContent || '';
          img.src = (res.data.photo_url || '') + '?v=' + Date.now();
          if (old) old.replaceWith(img);
        }
        showToast('Photo updated for ' + (photoName.textContent || 'that employee') + '.');
        closePhotoModal();
      } catch (err) {
        photoFail('Network error. Nothing was saved.');
      } finally {
        photoSave.disabled = false;
        photoSave.textContent = 'Save this photo';
      }
    });
  }

  if (empList) {
    empList.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-photo]');
      if (!btn) return;
      openPhotoModal(btn.dataset.photo, btn.dataset.name);
    });
  }

  /* Two stored faces for one person means the wrong row can answer a scan, so removing
     the face from a row has to be possible. It takes two clicks, because after it that
     person cannot check in until a new photo is saved. */
  if (empList) {
    empList.addEventListener('click', async (event) => {
      const btn = event.target.closest('[data-remove-photo]');
      if (!btn || btn.disabled) return;
      if (btn.dataset.armed !== '1') {
        btn.dataset.armed = '1';
        btn.title = 'Click again to remove the photo';
        showToast('Click again to remove the stored face for ' + (btn.dataset.name || 'that employee')
          + '. They cannot check in until you save a new photo.', null, false);
        setTimeout(() => {
          if (btn.dataset.armed === '1') { btn.dataset.armed = '0'; btn.title = 'Remove photo'; }
        }, 5000);
        return;
      }
      btn.disabled = true;
      try {
        const res = await postJSON('/api/employees/' + btn.dataset.removePhoto + '/photo/remove', {});
        if (res.status === 401) { window.location = '/admin/login?next=/admin'; return; }
        if (!res.ok) {
          showToast((res.data && res.data.message) || 'Could not remove that photo.', null, true);
          btn.disabled = false;
          return;
        }
        showToast(res.data.message || 'The stored face was removed.');
        window.location.reload();
      } catch (err) {
        showToast('Network error. Nothing was removed.', null, true);
        btn.disabled = false;
      }
    });
  }

  setInterval(refresh, REFRESH_MS);
  setInterval(tickUpdated, TICK_MS);
  tickUpdated();
  refresh();
})();
