/* My attendance: choose your punch, fix a punch that came out wrong, ask for a day off.

   The punch buttons work on this page because you signed in with your own password. The
   camera is there for anyone who prefers to confirm with their face: a scan then hands the
   same buttons a face token, and nothing is recorded until a button is tapped. */
(function () {
  const jump = document.getElementById('week-jump');
  if (!jump) return;
  jump.addEventListener('change', (event) => {
    const form = event.target.form;
    if (!form) return;
    if (form.requestSubmit) form.requestSubmit();
    else form.submit();
  });
})();

(function () {
  const { postJSON, getJSON } = window.FaceGate;
  const statusEl = document.getElementById('camera-status');
  const startBtn = document.getElementById('start-camera');
  const stopBtn = document.getElementById('stop-camera');
  const scanBtn = document.getElementById('scan-now');
  const chip = document.getElementById('cam-chip');
  const nextStep = document.getElementById('today-next');
  const msgEl = document.getElementById('punch-msg');
  const listEl = document.getElementById('punch-list');

  function setButtons(running) {
    startBtn.hidden = running;
    stopBtn.hidden = !running;
    scanBtn.hidden = !running;
    chip.hidden = !running;
  }

  let lastLine = { text: 'Camera off', state: 'idle' };
  let watching = false;

  function say(text, state) {
    lastLine = { text: text, state: state || 'idle' };
    if (!statusEl) return;
    statusEl.textContent = lastLine.text;
    statusEl.dataset.state = lastLine.state;
  }

  function message(text) {
    if (msgEl) msgEl.textContent = text || '';
  }

  const punch = window.FaceGatePunch.create({
    onPanel: (panel) => { if (nextStep && panel.note) nextStep.textContent = panel.note; },
    onMessage: message,
  });

  const scanner = window.FaceGateScanner.mount({
    video: document.getElementById('video'),
    statusEl: statusEl,
    stopAfterResult: true,
    onState: (state, reason) => {
      const on = state === 'on';
      setButtons(on);
      if (!on) {
        if (reason === 'result') {
          say(lastLine.text, lastLine.state);
          return;
        }
        if (state === 'error') {
          say('Camera unavailable', 'error');
          if (nextStep) nextStep.textContent = 'The camera could not start: ' + (reason || 'unknown reason') + '.';
          return;
        }
        say(reason === 'idle'
          ? 'Camera stopped after two minutes idle'
          : 'Camera off', 'idle');
      }
    },
    onResult: handle,
  });

  function handle(response, data) {
    if (!response) {
      say('Camera or network error', 'error');
      return;
    }
    if (response.status === 401) {
      window.location = '/login?next=/me';
      return;
    }
    if (response.ok && data.match && data.panel) {
      punch.setToken(data.token);
      punch.show(data.panel);
      say('Face matched', 'ok');
      message('Face matched. Choose the punch you mean.');
      return;
    }
    if (data.reason === 'not_you') {
      say('Not your account', 'warn');
      message(data.message || 'That is not the face on this account.');
      return;
    }
    if (data.reason === 'turn_needed') {
      watchTurn(data.token, data.direction);
      return;
    }
    if (response.status === 502 || data.reason === 'face_service_down') {
      say('Face service unavailable', 'error');
      return;
    }
    say('Looking for a face', 'idle');
  }

  function watchTurn(token, direction) {
    if (watching) return;
    scanner.pause(true);
    const ask = 'Turn your head to your ' + (direction === 'left' ? 'left' : 'right') + '.';
    say('Turn your head', 'warn');
    message(ask + ' A printed photo cannot turn.');
    if (!token) return;
    watching = true;
    scanner.watchTurn(token, direction, {
      tries: 2,
      onTrying: (attempt) => {
        say('Watching for the turn', 'warn');
        message(attempt === 1 ? ask : 'One more time: ' + ask);
      },
      onTurned: () => say('Turn seen, checking...', 'ok'),
      onMiss: () => {
        say("Didn't catch the turn", 'warn');
        message('Turn your head a little further and hold it for a moment.');
      },
      onGiveUp: (last) => {
        say('No turn seen', 'warn');
        message((last && last.reason === 'frozen')
          ? 'The camera sees no movement. Stand in the oval, check the light, then press Scan now.'
          : 'No turn seen. Press Scan now to try again.');
      },
      onStopped: () => {
        say('Camera off', 'idle');
        message('The camera stopped. Press Start camera to try again.');
      },
      onError: (err) => {
        const expired = err && err.reason === 'expired';
        say(expired ? 'Starting again' : 'Camera or network error', expired ? 'warn' : 'error');
      },
      onResult: (response, data) => {
        if (response && response.ok && data.turn && data.panel) {
          punch.setToken(data.token);
          punch.show(data.panel);
          say('Face matched', 'ok');
          message('Face matched. Choose the punch you mean.');
        }
      },
      onDone: () => { watching = false; scanner.pause(false); },
    });
  }

  /* ---------- today's punches ---------- */

  function escapeText(value) {
    const div = document.createElement('div');
    div.textContent = value == null ? '' : String(value);
    return div.innerHTML;
  }

  function renderPunches(rows) {
    if (!listEl) return;
    const items = (rows || []).map((row) => {
      const voided = row.voided
        ? ' <span class="punch-void">replaced</span>' : '';
      const meta = row.fix_status === 'pending'
        ? 'Waiting for the owner to answer'
        : (row.meta || '');
      const right = row.fix_status === 'pending'
        ? '<span class="badge badge-warn"><span class="dot"></span>Waiting</span>'
        : (row.voided ? ''
          : '<button class="punch-fix" type="button" data-fix="' + row.id + '" data-when="'
            + escapeText(row.time) + '" data-kind="' + escapeText(row.kind) + '">Fix</button>');
      return '<div class="punch-item' + (row.voided ? ' is-void' : '') + '" data-punch="' + row.id + '">'
        + '<div class="punch-time num">' + escapeText(row.time) + '</div>'
        + '<div class="punch-what"><div class="punch-label">' + escapeText(row.label) + voided
        + '</div><div class="punch-meta">' + escapeText(meta) + '</div></div>'
        + '<div class="spacer"></div>' + right + '</div>';
    });
    if (!items.length) items.push('<div class="feed-empty">Nothing recorded yet today.</div>');
    const primary = document.getElementById('punch-primary');
    const nextLabel = primary && !primary.hidden ? primary.querySelector('span').textContent : '';
    items.push('<div class="punch-item is-empty"><div class="punch-time num">--:--</div>'
      + '<div class="punch-what"><div class="punch-label">Not recorded yet</div>'
      + '<div class="punch-meta">' + (nextLabel ? escapeText(nextLabel) + ' when you are ready.'
        : 'Nothing more to record today.') + '</div></div></div>');
    listEl.innerHTML = items.join('');
  }

  async function refreshToday() {
    let res;
    try {
      res = await getJSON('/api/me/today');
    } catch (err) {
      return;
    }
    if (!res || !res.ok || !res.data || typeof res.data !== 'object') return;
    const data = res.data;
    const line = document.getElementById('today-line');
    if (line && data.shift) {
      line.textContent = 'Your shift ' + data.shift
        + (data.break_window ? ', break ' + data.break_window : '');
    }
    const paint = (id, value) => {
      const el = document.getElementById(id);
      if (el && typeof value === 'string' && value.trim()) el.textContent = value;
    };
    paint('today-break', data.break_window);
    paint('today-break-taken', data.break_taken);
    paint('today-check-out', data.check_out);
    paint('today-net', data.net);
    const reminder = document.getElementById('today-reminder');
    if (reminder) {
      reminder.textContent = data.reminder || '';
      reminder.hidden = !data.reminder;
    }
    if (data.panel) punch.show(data.panel);
    renderPunches(data.punches);
  }

  /* ---------- Fix sheet ---------- */

  const sheet = document.getElementById('fix-sheet');
  const fixForm = document.getElementById('fix-form');
  const fixSub = document.getElementById('fix-sub');
  const fixMsg = document.getElementById('fix-msg');
  const fixCancel = document.getElementById('fix-cancel');
  let fixPunchId = null;

  function openFix(id, when, kind) {
    fixPunchId = id;
    if (fixSub) fixSub.textContent = (kind ? kind.replace('_', ' ') : 'Punch') + ' at ' + when + ' · ' + new Date().toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' });
    if (fixMsg) fixMsg.textContent = '';
    if (sheet) sheet.hidden = false;
  }

  function closeFix() {
    if (sheet) sheet.hidden = true;
    fixPunchId = null;
  }

  if (listEl) {
    listEl.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-fix]');
      if (btn) openFix(btn.dataset.fix, btn.dataset.when, btn.dataset.kind);
    });
  }
  if (fixCancel) fixCancel.addEventListener('click', closeFix);
  if (fixForm) {
    fixForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!fixPunchId) return;
      const chosen = fixForm.querySelector('input[name=reason]:checked');
      const note = document.getElementById('fix-note');
      const send = document.getElementById('fix-send');
      if (send) send.disabled = true;
      const res = await postJSON('/api/me/fix', {
        punch_id: fixPunchId, reason: chosen ? chosen.value : '',
        note: note ? note.value : '',
      });
      const data = (res && res.data) || {};
      if (!res || !res.ok || !data.ok) {
        if (fixMsg) fixMsg.textContent = data.message || 'That could not be sent.';
        if (send) send.disabled = false;
        return;
      }
      closeFix();
      if (note) note.value = '';
      message(data.message || 'Sent to the owner.');
      refreshToday();
    });
  }

  /* ---------- leave requests (unchanged behaviour) ---------- */

  const leaveForm = document.getElementById('leave-form');
  if (leaveForm) {
    leaveForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const dayInput = document.getElementById('leave-day');
      const noteInput = document.getElementById('leave-note');
      const leaveMessage = document.getElementById('leave-msg');
      const submit = document.getElementById('leave-submit');
      const day = dayInput ? dayInput.value : '';
      if (!day) {
        if (leaveMessage) leaveMessage.textContent = 'Pick a day first.';
        return;
      }
      submit.disabled = true;
      try {
        const res = await postJSON('/api/leave', { day: day, note: noteInput ? noteInput.value : '' });
        if (res.status === 401) { window.location = '/login?next=/me'; return; }
        if (!res.ok || !res.data || !res.data.ok) {
          if (leaveMessage) leaveMessage.textContent = (res.data && res.data.message) || 'That day could not be asked for.';
          submit.disabled = false;
          return;
        }
        window.location.reload();
      } catch (err) {
        if (leaveMessage) leaveMessage.textContent = 'Network error. Nothing was sent.';
        submit.disabled = false;
      }
    });
  }

  const leaveList = document.getElementById('leave-list');
  if (leaveList) {
    const leaveMsg = document.getElementById('leave-msg');
    const leaveSay = (text) => { if (leaveMsg) leaveMsg.textContent = text; };
    const rowOf = (id) => leaveList.querySelector('.leave-item[data-leave="' + id + '"]');
    const formOf = (id) => document.getElementById('leave-edit-' + id);
    const enable = (el, on) => { if (el) el.disabled = on; };
    const showEdit = (id, on) => {
      const form = formOf(id);
      if (form) form.hidden = !on;
      const row = rowOf(id);
      const edit = row && row.querySelector('[data-edit]');
      if (edit) edit.hidden = on;
    };

    leaveList.addEventListener('click', async (event) => {
      const editBtn = event.target.closest('[data-edit]');
      const discardBtn = event.target.closest('[data-discard]');
      const cancelBtn = event.target.closest('[data-cancel]');

      if (editBtn) {
        showEdit(editBtn.dataset.edit, true);
        return;
      }
      if (discardBtn) {
        showEdit(discardBtn.dataset.discard, false);
        return;
      }
      if (cancelBtn) {
        const id = cancelBtn.dataset.cancel;
        if (!window.confirm('Cancel this request? Your admin will see it as withdrawn.')) return;
        enable(cancelBtn, true);
        try {
          const res = await postJSON('/api/leave/' + id + '/withdraw', {});
          if (res.status === 401) { window.location = '/login?next=/me'; return; }
          if (!res.ok || !res.data || !res.data.ok) {
            leaveSay((res.data && res.data.message) || 'That request could not be cancelled.');
            enable(cancelBtn, false);
            return;
          }
          const row = rowOf(id);
          if (row) {
            const badge = row.querySelector('.badge');
            if (badge) {
              badge.className = 'badge badge-muted';
              badge.innerHTML = '<span class="dot"></span>' + res.data.status_label;
            }
            const actions = row.querySelector('.leave-actions');
            if (actions) actions.remove();
          }
          const form = formOf(id);
          if (form) form.remove();
          leaveSay(res.data.message);
        } catch (err) {
          leaveSay('Network error. Nothing was sent.');
          enable(cancelBtn, false);
        }
      }
    });

    leaveList.addEventListener('submit', async (event) => {
      const form = event.target.closest('[data-form]');
      if (!form) return;
      event.preventDefault();
      const id = form.dataset.form;
      const day = form.querySelector('input[name=day]').value;
      const note = form.querySelector('input[name=note]').value;
      const save = form.querySelector('button[type=submit]');
      if (!day) { leaveSay('Pick a day first.'); return; }
      enable(save, true);
      try {
        const res = await postJSON('/api/leave/' + id + '/edit', { day: day, note: note });
        if (res.status === 401) { window.location = '/login?next=/me'; return; }
        if (!res.ok || !res.data || !res.data.ok) {
          leaveSay((res.data && res.data.message) || 'That change could not be saved.');
          enable(save, false);
          return;
        }
        const row = rowOf(id);
        if (row) {
          const name = row.querySelector('.leave-id .n');
          const meta = row.querySelector('.leave-meta');
          if (name) name.textContent = res.data.day_label;
          if (meta) meta.textContent = res.data.meta;
        }
        showEdit(id, false);
        leaveSay(res.data.message);
        enable(save, false);
      } catch (err) {
        leaveSay('Network error. Nothing was saved.');
        enable(save, false);
      }
    });
  }

  setInterval(refreshToday, 10000);
  window.addEventListener('focus', refreshToday);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshToday(); });

  startBtn.addEventListener('click', () => scanner.start());
  stopBtn.addEventListener('click', () => scanner.stop('manual'));
  scanBtn.addEventListener('click', () => scanner.scan());
  const againBtn = document.getElementById('scan-again');
  if (againBtn) againBtn.addEventListener('click', () => { message(''); scanner.start(); });

  setButtons(false);
  say('Camera off', 'idle');
})();
