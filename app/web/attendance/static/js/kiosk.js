/* Kiosk screen: continuous scanning, one clear outcome per state. */
(function () {
  const { startCamera, captureFrame, postJSON, esc, sleep } = window.FaceGate;

  const video = document.getElementById('video');
  const overlay = document.getElementById('result');
  const card = document.getElementById('result-card');
  const avatarEl = document.getElementById('result-avatar');
  const titleEl = document.getElementById('result-title');
  const lineEl = document.getElementById('result-line');
  const metaEl = document.getElementById('result-meta');
  const statusEl = document.getElementById('camera-status');
  const hintEl = document.getElementById('hint');
  const scanBtn = document.getElementById('scan');
  const clockTime = document.getElementById('clock-time');
  const clockDate = document.getElementById('clock-date');

  const SCAN_INTERVAL_MS = 2200;
  const OVERLAY_MS = 6500;

  let busy = false;
  let paused = false;
  let cameraReady = false;
  let overlayTimer = null;
  let lastNoMatchShownAt = 0;

  function setStatus(text, state) {
    statusEl.textContent = text;
    statusEl.dataset.state = state || 'idle';
  }

  function tickClock() {
    const now = new Date();
    clockTime.textContent = now.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
    clockDate.textContent = now.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' });
  }

  function hideOverlay() {
    clearTimeout(overlayTimer);
    overlay.hidden = true;
    paused = false;
  }

  function showOverlay(kind, options) {
    paused = true;
    clearTimeout(overlayTimer);
    card.className = 'result-card' + (kind === 'ok' ? '' : ' ' + kind);
    avatarEl.textContent = options.initials || '!';
    avatarEl.style.setProperty('--h', options.hue == null ? 220 : options.hue);
    titleEl.textContent = options.title;
    lineEl.textContent = options.line || '';
    metaEl.textContent = options.meta || '';
    overlay.hidden = false;
    overlayTimer = setTimeout(hideOverlay, OVERLAY_MS);
  }

  function handle(response) {
    const data = response.data || {};

    if (response.ok && data.match) {
      const checkedIn = data.kind === 'check_in';
      const verb = data.duplicate
        ? 'Already recorded'
        : checkedIn ? 'Checked in' : 'Checked out';
      const bits = [];
      if (data.duplicate) bits.push('Last scan was a moment ago, nothing changed.');
      if (data.late) bits.push('Marked as a late arrival.');
      showOverlay('ok', {
        initials: window.FaceGate.initials(data.name),
        hue: window.FaceGate.hue(data.name),
        title: 'Welcome, ' + (data.name || ''),
        line: verb + ' at ' + data.time,
        meta: bits.join(' '),
      });
      setStatus('Recorded', 'ok');
      return;
    }

    if (response.status === 502 || data.reason === 'face_service_down') {
      setStatus('Face service unavailable', 'error');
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
        setStatus('Looking for a face…', 'idle');
        hintEl.textContent = 'Stand in front of the camera and look straight at it. Scanning starts automatically.';
        break;
      case 'no_employees':
        setStatus('Nobody enrolled yet', 'warn');
        hintEl.textContent = 'No one has been enrolled, so there is nothing to match against.';
        showOverlay('warn', {
          initials: '?',
          title: 'No one is enrolled yet',
          line: 'Add the first employee from the admin dashboard.',
          meta: 'Sign in, open “Add employee”, and capture a photo.',
        });
        break;
      case 'inactive':
        setStatus('Access disabled', 'warn');
        showOverlay('warn', {
          initials: window.FaceGate.initials(data.name || ''),
          hue: window.FaceGate.hue(data.name || ''),
          title: data.name || 'Employee',
          line: 'This employee is disabled, so nothing was recorded.',
          meta: 'Re-enable them from the admin dashboard.',
        });
        break;
      case 'no_match':
      default: {
        setStatus('Not recognised', 'warn');
        hintEl.textContent = 'Not recognised. Move a little closer and keep your face in the oval.';
        const now = Date.now();
        if (now - lastNoMatchShownAt > 10000) {
          lastNoMatchShownAt = now;
          showOverlay('warn', {
            initials: '?',
            title: 'Not recognised',
            line: 'That face is not enrolled, or the photo is unclear.',
            meta: 'Try again, or ask the owner to add you.',
          });
        }
        break;
      }
    }
  }

  async function scan() {
    if (busy || paused || !cameraReady) return;
    busy = true;
    scanBtn.disabled = true;
    try {
      const frame = captureFrame(video);
      const response = await postJSON('/api/verify', { image_b64: frame });
      handle(response);
    } catch (err) {
      setStatus('Camera or network error', 'error');
      hintEl.textContent = err && err.message ? err.message : 'Something went wrong. Please try again.';
    } finally {
      busy = false;
      scanBtn.disabled = false;
    }
  }

  async function loop() {
    while (true) {
      if (!document.hidden) await scan();
      await sleep(SCAN_INTERVAL_MS);
    }
  }

  async function boot() {
    try {
      await startCamera(video);
      cameraReady = true;
      setStatus('Camera ready', 'ok');
      hintEl.textContent = 'Stand in front of the camera and look straight at it. Scanning starts automatically.';
      loop();
    } catch (err) {
      cameraReady = false;
      setStatus('Camera unavailable', 'error');
      hintEl.textContent = (err && err.message ? err.message : 'Could not open the camera.')
        + ' Allow camera access, then reload the page.';
    }
  }

  overlay.addEventListener('click', hideOverlay);
  scanBtn.addEventListener('click', () => { hideOverlay(); scan(); });
  setInterval(tickClock, 1000);
  tickClock();
  boot();
})();
