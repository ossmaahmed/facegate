/* Kiosk screen: the camera runs until someone stops it, and every outcome is clear. */
(function () {
  const overlay = document.getElementById('result');
  const card = document.getElementById('result-card');
  const avatarEl = document.getElementById('result-avatar');
  const titleEl = document.getElementById('result-title');
  const lineEl = document.getElementById('result-line');
  const metaEl = document.getElementById('result-meta');
  const statusEl = document.getElementById('camera-status');
  const hintEl = document.getElementById('hint');
  const scanBtn = document.getElementById('scan');
  const startBtn = document.getElementById('start-camera');
  const stopBtn = document.getElementById('stop-camera');
  const chip = document.getElementById('cam-chip');
  const clockTime = document.getElementById('clock-time');
  const clockDate = document.getElementById('clock-date');
  const videoEl = document.getElementById('video');
  const frameEl = document.getElementById('camera-frame');

  const OVERLAY_MS = 6500;
  const HINT_READY = 'Stand in front of the camera and follow the instruction on screen.';

  let overlayTimer = null;
  // One turn watch at a time: a scan already in flight when the first watch started
  // would otherwise open a second one and the two would overwrite each other's messages.
  let watching = false;

  const scanner = window.FaceGateScanner.mount({
    video: document.getElementById('video'),
    statusEl: statusEl,
    stopAfterResult: false,
    onState: (state, reason) => {
      const on = state === 'on';
      startBtn.hidden = on;
      stopBtn.hidden = !on;
      scanBtn.hidden = !on;
      chip.hidden = !on;
      if (!on) {
        scanner.setStatus('Camera off', 'idle');
        hintEl.textContent = reason === 'idle'
          ? 'The camera stopped after two minutes without a scan. Press Start camera when the next person arrives.'
          : 'Press Start camera, then stand in front of it. Check-in, break and check-out are recorded automatically.';
      } else {
        hintEl.textContent = HINT_READY;
        syncFrameAspect();
      }
    },
    onResult: handle,
  });

  /* The frame follows the camera's own shape, so the picture is never stretched or
     cropped and the guide oval stays centred on the face. */
  function syncFrameAspect() {
    if (!frameEl || !videoEl.videoWidth || !videoEl.videoHeight) return;
    frameEl.style.aspectRatio = videoEl.videoWidth + ' / ' + videoEl.videoHeight;
  }

  videoEl.addEventListener('loadedmetadata', syncFrameAspect);
  videoEl.addEventListener('resize', syncFrameAspect);
  syncFrameAspect();

  function tickClock() {
    const now = new Date();
    clockTime.textContent = now.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
    clockDate.textContent = now.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' });
  }

  function hideOverlay() {
    clearTimeout(overlayTimer);
    overlay.hidden = true;
    scanner.pause(false);
  }

  function showOverlay(kind, options) {
    scanner.pause(true);
    clearTimeout(overlayTimer);
    card.className = 'result-card' + (kind === 'ok' ? '' : ' ' + kind);
    avatarEl.textContent = options.initials || '!';
    titleEl.textContent = options.title;
    lineEl.textContent = options.line || '';
    metaEl.textContent = options.meta || '';
    overlay.hidden = false;
    overlayTimer = setTimeout(hideOverlay, OVERLAY_MS);
  }

  const VERBS = {
    check_in: 'Checked in',
    break_start: 'Break started',
    break_end: 'Break ended',
    check_out: 'Checked out',
  };

  function handle(response, data) {
    // A scan that was in flight when the camera stopped is not a result.
    if (!scanner.isRunning()) return;
    if (!response) {
      scanner.setStatus('Camera or network error', 'error');
      hintEl.textContent = data && data.message ? data.message : 'Something went wrong. Please try again.';
      return;
    }

    if (response.ok && data.match && data.refused) {
      // Nothing was written: this person already finished their day.
      scanner.setStatus('Done for today', 'warn');
      showOverlay('warn', {
        initials: window.FaceGate.initials(data.name || ''),
        title: data.name || 'Done',
        line: data.message || 'You are done for the day. See you tomorrow.',
        meta: 'Nothing was recorded.',
      });
      return;
    }

    if (response.ok && data.match) {
      const bits = [];
      if (data.duplicate) bits.push('Last scan was a moment ago, nothing changed.');
      if (data.late_minutes) bits.push('Marked late by ' + data.late_minutes + ' min.');
      const verb = VERBS[data.kind] || 'Recorded';
      const line = data.duplicate ? 'Already recorded at ' + data.time : verb + ' at ' + data.time;
      showOverlay('ok', {
        initials: window.FaceGate.initials(data.name),
        title: (data.kind === 'check_out' ? 'See you tomorrow, ' : 'Welcome, ') + (data.name || ''),
        line: line,
        meta: bits.join(' '),
      });
      scanner.setStatus('Recorded', 'ok');
      return;
    }

    if (response.status === 502 || data.reason === 'face_service_down') {
      scanner.setStatus('Face service unavailable', 'error');
      hintEl.textContent = 'The recognition service is not responding. Starting it again usually fixes this.';
      showOverlay('fail', {
        initials: '!',
        title: 'Service unavailable',
        line: 'The face recognition service is not responding.',
        meta: 'Nothing was recorded. Please try again in a moment.',
      });
      return;
    }

    switch (data.reason) {
      case 'no_face':
        scanner.setStatus('Looking for a face', 'idle');
        hintEl.textContent = HINT_READY;
        break;
      case 'no_employees':
        scanner.setStatus('Nobody enrolled yet', 'warn');
        hintEl.textContent = 'No one has been enrolled, so there is nothing to match against.';
        showOverlay('warn', {
          initials: '?',
          title: 'No one is enrolled yet',
          line: 'Add the first employee from the admin dashboard.',
          meta: 'Sign in, open Add employee, and capture a photo.',
        });
        break;
      case 'turn_needed':
        watchTurn(data.token, data.direction);
        break;
      case 'too_early':
        scanner.setStatus('Too early to check in', 'warn');
        hintEl.textContent = data.message || 'Check-in is not open yet.';
        showOverlay('warn', {
          initials: window.FaceGate.initials(data.name || ''),
          title: 'Too early to check in',
          line: data.message || 'Check-in is not open yet.',
          meta: 'Nothing was recorded.',
        });
        break;
      case 'inactive':
        scanner.setStatus('Access disabled', 'warn');
        showOverlay('warn', {
          initials: window.FaceGate.initials(data.name || ''),
          title: data.name || 'Employee',
          line: 'This employee is disabled, so nothing was recorded.',
          meta: 'Re-enable them from the admin dashboard.',
        });
        break;
      case 'no_match':
      default:
        scanner.setStatus('Not recognised', 'warn');
        hintEl.textContent = 'Not recognised. Move a little closer and keep your face in the oval.';
        showOverlay('warn', {
          initials: '?',
          title: 'Not recognised',
          line: 'That face is not enrolled, or the photo is unclear.',
          meta: 'Try again, or ask the owner to add you.',
        });
        break;
    }
  }

  /* The face is known, only the turn is missing. Say what to do at each step and ask
     again, rather than sitting on one prompt forever. */
  function watchTurn(token, direction) {
    if (watching) return;
    scanner.pause(true);
    const ask = 'Turn your head to your ' + (direction === 'left' ? 'left' : 'right') + '.';
    scanner.setStatus('Turn your head', 'warn');
    hintEl.textContent = ask + ' A printed photo cannot turn.';
    if (!token) return;
    watching = true;
    scanner.watchTurn(token, direction, {
      tries: 2,
      onTrying: (attempt) => {
        scanner.setStatus('Watching for the turn', 'warn');
        hintEl.textContent = attempt === 1 ? ask : 'One more time: ' + ask;
      },
      onTurned: () => {
        scanner.setStatus('Turn seen, checking...', 'ok');
        hintEl.textContent = 'Turn seen, checking...';
      },
      onMiss: (attempt, tries, data) => {
        scanner.setStatus("Didn't catch the turn", 'warn');
        hintEl.textContent = 'Turn your head a little further and hold it for a moment.';
      },
      onGiveUp: (last) => {
        scanner.setStatus('No turn seen', 'warn');
        hintEl.textContent = (last && last.reason === 'frozen')
          ? 'The camera sees no movement. Stand in the oval and check the light, then try again.'
          : 'No turn seen. Stand in the oval, then turn your head when it asks.';
      },
      onStopped: () => {
        scanner.setStatus('Camera off', 'idle');
        hintEl.textContent = 'The camera stopped. Press Start camera when the next person arrives.';
      },
      onError: (err) => {
        const expired = err && err.reason === 'expired';
        scanner.setStatus(expired ? 'Starting again' : 'Camera or network error', expired ? 'warn' : 'error');
        hintEl.textContent = expired
          ? 'That check took too long, so it restarted. Look at the camera.'
          : 'Something went wrong. Please try again.';
      },
      onResult: (response, data) => {
        if (response && response.ok) handle(response, data);
      },
      onDone: () => { watching = false; scanner.pause(false); },
    });
  }

  overlay.addEventListener('click', hideOverlay);
  startBtn.addEventListener('click', () => scanner.start());
  stopBtn.addEventListener('click', () => scanner.stop('manual'));
  scanBtn.addEventListener('click', () => { hideOverlay(); scanner.scan(); });

  setInterval(tickClock, 1000);
  tickClock();
  scanner.start();
})();
