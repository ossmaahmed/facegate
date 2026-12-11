/* Kiosk screen: the camera runs until someone stops it. A face opens the punch panel,
   and nothing is recorded until the person taps the punch they mean. */
(function () {
  const { initials } = window.FaceGate;
  const statusEl = document.getElementById('camera-status');
  const hintEl = document.getElementById('panel-hint');
  const scanBtn = document.getElementById('scan');
  const startBtn = document.getElementById('start-camera');
  const stopBtn = document.getElementById('stop-camera');
  const chip = document.getElementById('cam-chip');
  const clockTime = document.getElementById('clock-time');
  const clockDate = document.getElementById('clock-date');
  const videoEl = document.getElementById('video');
  const frameEl = document.getElementById('camera-frame');
  const matchChip = document.getElementById('match-chip');
  const confidenceEl = document.getElementById('confidence');

  const HINT_READY = 'Stand in front of the camera. Your name comes up on the right, then you choose what to record.';
  const HINT_OFF = 'Press Start camera, then stand in front of it.';
  // How long a panel stays up with nobody touching it before it clears itself. The person
  // who walked past is not the person standing there now.
  const PANEL_MS = 20000;

  let panelTimer = null;
  let watching = false;
  let overlayOpen = false;

  const punch = window.FaceGatePunch.create({
    onPanel: () => { overlayOpen = false; armPanelReset(); },
    onMessage: (text) => {
      if (text) hintEl.textContent = text;
      else hintEl.textContent = HINT_READY;
    },
  });

  const scanner = window.FaceGateScanner.mount({
    video: videoEl,
    statusEl: statusEl,
    stopAfterResult: false,
    onState: (state, reason) => {
      const on = state === 'on';
      startBtn.hidden = on;
      stopBtn.hidden = !on;
      scanBtn.hidden = !on;
      chip.hidden = !on;
      if (state === 'error') {
        // A camera that would not start is not a camera that was switched off: keep the
        // reason on screen and leave Start camera as the way to try again.
        clearPanel();
        scanner.setStatus('Camera unavailable', 'error');
        hintEl.textContent = 'The camera did not start. Check that it is connected and that the browser is allowed to use it, then press Start camera again.';
      } else if (!on) {
        clearPanel();
        scanner.setStatus('Camera off', 'idle');
        hintEl.textContent = reason === 'idle'
          ? 'The camera stopped after two minutes without a scan. Press Start camera when the next person arrives.'
          : HINT_OFF;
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
    if (!frameEl) return;
    if (!videoEl.videoWidth || !videoEl.videoHeight) {
      frameEl.classList.remove('has-feed');
      return;
    }
    frameEl.style.aspectRatio = videoEl.videoWidth + ' / ' + videoEl.videoHeight;
    // With a picture in it the frame takes the camera's own shape, which can be shorter
    // than the panel beside it; centre it instead of leaving the slack under the picture.
    frameEl.classList.add('has-feed');
  }

  videoEl.addEventListener('loadedmetadata', syncFrameAspect);
  videoEl.addEventListener('resize', syncFrameAspect);
  syncFrameAspect();

  function tickClock() {
    const now = new Date();
    clockTime.textContent = now.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
    clockDate.textContent = now.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' });
  }

  function armPanelReset() {
    clearTimeout(panelTimer);
    panelTimer = setTimeout(() => {
      if (overlayOpen) return;
      clearPanel();
      hintEl.textContent = HINT_READY;
      scanner.setStatus('Camera ready', 'ok');
      scanner.pause(false);
    }, PANEL_MS);
  }

  function clearPanel() {
    clearTimeout(panelTimer);
    punch.hide();
    punch.setToken(null);
    if (matchChip) matchChip.hidden = true;
    if (confidenceEl) confidenceEl.hidden = true;
  }

  function showIdentity(data) {
    const panel = data.panel || {};
    punch.setToken(data.token);
    punch.show(panel);
    if (matchChip) matchChip.hidden = false;
    if (confidenceEl) {
      const score = typeof data.score === 'number' ? data.score : null;
      confidenceEl.hidden = score === null;
      if (score !== null) confidenceEl.textContent = (score * 100).toFixed(1) + '% confidence';
    }
    scanner.setStatus('Face matched', 'ok');
    hintEl.textContent = 'Not you? Step back and the panel resets on its own.';
    scanner.pause(true);
  }

  function handle(response, data) {
    // A scan that was in flight when the camera stopped is not a result.
    if (!scanner.isRunning()) return;
    if (!response) {
      scanner.setStatus('Camera or network error', 'error');
      hintEl.textContent = (data && data.message) || 'Something went wrong. Please try again.';
      return;
    }

    if (response.ok && data.match && data.panel) {
      showIdentity(data);
      return;
    }

    if (response.status === 502 || data.reason === 'face_service_down') {
      scanner.setStatus('Face service unavailable', 'error');
      hintEl.textContent = 'The recognition service is not responding. Starting it again usually fixes this.';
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
        break;
      case 'turn_needed':
        watchTurn(data.token, data.direction);
        break;
      case 'not_you':
        scanner.setStatus('Not your account', 'warn');
        hintEl.textContent = data.message || 'That is not the face on this account.';
        break;
      case 'inactive':
        scanner.setStatus('Access disabled', 'warn');
        hintEl.textContent = 'This employee is disabled, so nothing was recorded.';
        break;
      case 'no_match':
      default:
        scanner.setStatus('Not recognised', 'warn');
        hintEl.textContent = 'Not recognised. Move a little closer and keep your face in the oval.';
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
      onMiss: () => {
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
        hintEl.textContent = HINT_OFF;
      },
      onError: (err) => {
        const expired = err && err.reason === 'expired';
        scanner.setStatus(expired ? 'Starting again' : 'Camera or network error', expired ? 'warn' : 'error');
        hintEl.textContent = expired
          ? 'That check took too long, so it restarted. Look at the camera.'
          : 'Something went wrong. Please try again.';
      },
      onResult: (response, data) => {
        if (response && response.ok && data.turn && data.panel) {
          showIdentity({ panel: data.panel, token: data.token });
        }
      },
      onDone: () => { watching = false; scanner.pause(false); },
    });
  }

  startBtn.addEventListener('click', () => scanner.start());
  stopBtn.addEventListener('click', () => scanner.stop('manual'));
  scanBtn.addEventListener('click', () => scanner.scan());

  setInterval(tickClock, 1000);
  tickClock();
  scanner.start();
})();
