/* My attendance: scan from this device, then stop and offer Scan again. */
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
  // One blink watch at a time, so two scans in flight cannot talk over each other.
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
      if (data.reason === 'no_blink') {
        watchBlink(data.token);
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

  /* The face is known, only the blink is missing. Say what happens at each step and ask
     for another try instead of repeating the same prompt. */
  function watchBlink(token) {
    if (watching) return;
    scanner.pause(true);
    say('Blink to confirm', 'warn');
    if (nextStep) nextStep.textContent = 'Hold still and blink once. A photo cannot blink.';
    if (!token) return;
    watching = true;
    scanner.watchBlink(token, {
      tries: 3,
      onTrying: (attempt) => {
        say('Watching for a blink', 'warn');
        if (nextStep) nextStep.textContent = attempt === 1
          ? 'Hold still and blink once. A photo cannot blink.'
          : 'One more time: look at the camera and blink once.';
      },
      onBlink: () => {
        say('Blink detected, checking...', 'ok');
        if (nextStep) nextStep.textContent = 'Blink detected, checking...';
      },
      onMiss: () => {
        say("Didn't catch a blink", 'warn');
        if (nextStep) nextStep.textContent = "Didn't catch a blink. Try again: look at the camera and blink once.";
      },
      onGiveUp: (last) => {
        say('No blink seen', 'warn');
        if (nextStep) {
          nextStep.textContent = (last && last.message)
            ? last.message
            : 'No blink seen. Press Scan now to try again.';
        }
        againBtn.hidden = false;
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
