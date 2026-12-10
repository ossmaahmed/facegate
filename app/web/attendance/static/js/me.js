/* My attendance: scan from this device, then stop and offer Scan again. */

/* The week's date box: picking a day loads that day's week. The hidden submit button in
   the form still does the job when JavaScript is off. */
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
  const { postJSON } = window.FaceGate;
  const statusEl = document.getElementById('camera-status');
  const startBtn = document.getElementById('start-camera');
  const stopBtn = document.getElementById('stop-camera');
  const scanBtn = document.getElementById('scan-now');
  const againBtn = document.getElementById('scan-again');
  const chip = document.getElementById('cam-chip');
  const nextStep = document.querySelector('.tp-hint');

  const VERBS = {
    check_in: 'Checked in',
    break_start: 'Break started',
    break_end: 'Break ended',
    check_out: 'Checked out',
  };

  function setButtons(running) {
    startBtn.hidden = running;
    stopBtn.hidden = !running;
    scanBtn.hidden = !running;
    chip.hidden = !running;
  }

  // The result line has to survive the stop that follows it, so it is kept here and
  // painted again once the camera has finished shutting down.
  let lastLine = { text: 'Camera off', state: 'idle' };
  // One turn watch at a time, so two scans in flight cannot talk over each other.
  let watching = false;

  function say(text, state) {
    lastLine = { text: text, state: state || 'idle' };
    if (!statusEl) return;
    statusEl.textContent = lastLine.text;
    statusEl.dataset.state = lastLine.state;
  }

  const scanner = window.FaceGateScanner.mount({
    video: document.getElementById('video'),
    statusEl: statusEl,
    stopAfterResult: true,
    onState: (state, reason) => {
      const on = state === 'on';
      setButtons(on);
      if (!on) {
        if (reason === 'result') {
          say(lastLine.text, lastLine.state); // the camera stopped because the scan landed
          return;
        }
        if (state === 'error') {
          // The real reason, not a blank "Camera off": a refused permission and a camera
          // another program is holding look like nothing at all otherwise.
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
      if (response.ok && data.match && !data.refused) {
        const verb = VERBS[data.kind] || 'Recorded';
        say(data.duplicate ? 'Already recorded at ' + data.time : verb + ' at ' + data.time, 'ok');
        if (nextStep) {
          nextStep.textContent = data.duplicate
            ? 'Nothing changed. Your last scan was a moment ago.'
            : 'Recorded. Reload to see the day update.';
        }
        againBtn.hidden = false;
        againBtn.focus();
        return;
      }
      if (response.ok && data.refused) {
        say('Done for today', 'warn');
        if (nextStep) nextStep.textContent = data.message || 'You are done for the day. See you tomorrow.';
        againBtn.hidden = false;
        return;
      }
      if (data.reason === 'not_you') {
        say('Not your account', 'warn');
        if (nextStep) nextStep.textContent = data.message || 'That is not the face on this account.';
        againBtn.hidden = false;
        return;
      }
      if (data.reason === 'turn_needed') {
        watchTurn(data.token, data.direction);
        return;
      }
      if (data.reason === 'too_early') {
        say('Too early to check in', 'warn');
        if (nextStep) nextStep.textContent = data.message || 'Check-in is not open yet.';
        againBtn.hidden = false;
        return;
      }
      if (data.reason === 'inactive') {
        say('Account disabled', 'warn');
        if (nextStep) nextStep.textContent = 'This account is disabled, so nothing was recorded.';
        return;
      }
      if (response.status === 502 || data.reason === 'face_service_down') {
        say('Face service unavailable', 'error');
        return;
      }
      say('Looking for a face', 'idle');
  }

  /* The face is known, only the turn is missing. Say what to do at each step and ask
     again instead of repeating the same prompt. */
  function watchTurn(token, direction) {
    if (watching) return;
    scanner.pause(true);
    const ask = 'Turn your head to your ' + (direction === 'left' ? 'left' : 'right') + '.';
    say('Turn your head', 'warn');
    if (nextStep) nextStep.textContent = ask + ' A printed photo cannot turn.';
    if (!token) return;
    watching = true;
    scanner.watchTurn(token, direction, {
      tries: 2,
      onTrying: (attempt) => {
        say('Watching for the turn', 'warn');
        if (nextStep) nextStep.textContent = attempt === 1 ? ask : 'One more time: ' + ask;
      },
      onTurned: () => {
        say('Turn seen, checking...', 'ok');
        if (nextStep) nextStep.textContent = 'Turn seen, checking...';
      },
      onMiss: (attempt, tries, data) => {
        say("Didn't catch the turn", 'warn');
        // Words, not the measurements: the numbers belong in the log, not in front of the
        // person being checked.
        if (nextStep) nextStep.textContent = 'Turn your head a little further and hold it for a moment.';
      },
      onGiveUp: (last) => {
        say('No turn seen', 'warn');
        if (nextStep) {
          nextStep.textContent = (last && last.reason === 'frozen')
            ? 'The camera sees no movement. Stand in the oval, check the light, then press Scan now.'
            : 'No turn seen. Press Scan now to try again.';
        }
        againBtn.hidden = false;
      },
      onStopped: () => {
        say('Camera off', 'idle');
        if (nextStep) nextStep.textContent = 'The camera stopped. Press Start camera to try again.';
      },
      onError: (err) => {
        const expired = err && err.reason === 'expired';
        say(expired ? 'Starting again' : 'Camera or network error', expired ? 'warn' : 'error');
        if (nextStep && expired) nextStep.textContent = 'That check took too long, so it restarted. Look at the camera.';
      },
      onResult: (response, data) => {
        if (response && response.ok) handle(response, data);
        scanner.stop('result');
      },
      onDone: () => { watching = false; scanner.pause(false); },
    });
  }

  // Leave requests: the employee asks, the owner decides.
  const leaveForm = document.getElementById('leave-form');
  if (leaveForm) {
    leaveForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const dayInput = document.getElementById('leave-day');
      const noteInput = document.getElementById('leave-note');
      const message = document.getElementById('leave-msg');
      const submit = document.getElementById('leave-submit');
      const day = dayInput ? dayInput.value : '';
      if (!day) {
        if (message) message.textContent = 'Pick a day first.';
        return;
      }
      submit.disabled = true;
      try {
        const res = await postJSON('/api/leave', { day: day, note: noteInput ? noteInput.value : '' });
        if (res.status === 401) { window.location = '/login?next=/me'; return; }
        // Only a real success reloads: an HTML answer (a redirect to the sign-in page,
        // say) is not a saved leave request.
        if (!res.ok || !res.data || !res.data.ok) {
          if (message) message.textContent = (res.data && res.data.message) || 'That day could not be asked for.';
          submit.disabled = false;
          return;
        }
        window.location.reload();
      } catch (err) {
        if (message) message.textContent = 'Network error. Nothing was sent.';
        submit.disabled = false;
      }
    });
  }

  /* A request that is still waiting can be changed or taken back. Both answer the same
     way as asking does, so a redirect to the sign-in page is caught as a 401 and not
     mistaken for a save. Answered requests are records: the buttons are not on them. */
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

  /* The hours on this page come from the admin's saved schedule, and the schedule is read
     live on every request. So a change the admin saves shows up here on its own: the page
     asks again every ten seconds, and immediately when the tab comes back into view,
     instead of leaving the employee with stale numbers until they reload or sign in. */
  const todayLine = document.getElementById('today-line');
  const todayShift = document.getElementById('today-shift');
  const todayBreak = document.getElementById('today-break');
  const todayBreakTaken = document.getElementById('today-break-taken');
  const todayCheckOut = document.getElementById('today-check-out');
  const todayNet = document.getElementById('today-net');
  const todayNext = document.getElementById('today-next');
  const todayReminder = document.getElementById('today-reminder');

  /* The panel is painted by the server first. A repaint only ever replaces a value with
     a real one: an empty field in a partial or failed answer leaves what is on screen
     alone rather than blanking the row. */
  function paint(el, value) {
    if (!el || typeof value !== 'string') return;
    const text = value.trim();
    if (!text) return;
    el.textContent = text;
  }

  async function refreshToday() {
    let res;
    try {
      res = await window.FaceGate.getJSON('/api/me/today');
    } catch (err) {
      return; // a network blip leaves the page as it is
    }
    if (!res || !res.ok || !res.data || typeof res.data !== 'object') return;
    const data = res.data;
    if (todayLine && data.shift) {
      todayLine.textContent = 'Your shift ' + data.shift
        + (data.break_window ? ', break ' + data.break_window : '');
    }
    paint(todayShift, data.shift);
    paint(todayBreak, data.break_window);
    paint(todayBreakTaken, data.break_taken);
    paint(todayCheckOut, data.check_out);
    paint(todayNet, data.net);
    paint(todayNext, data.next_step);
    if (todayReminder) {
      const reminder = data.reminder || '';
      todayReminder.textContent = reminder;
      todayReminder.hidden = !reminder;
    }
  }

  setInterval(refreshToday, 10000);
  window.addEventListener('focus', refreshToday);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshToday(); });

  startBtn.addEventListener('click', () => scanner.start());
  stopBtn.addEventListener('click', () => scanner.stop('manual'));
  scanBtn.addEventListener('click', () => scanner.scan());
  againBtn.addEventListener('click', () => window.location.reload());

  setButtons(false);
  say('Camera off', 'idle');
})();
