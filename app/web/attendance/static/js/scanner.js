/* One camera and one scan loop, shared by the kiosk and My attendance.

   The page supplies the elements and decides what a result looks like; the meaning of
   a scan is worked out on the server, in /api/verify. Two things this owns that the
   old kiosk code did not: Stop actually stops the camera tracks, and two minutes
   without a scan result stops it as well so the camera light does not stay on all
   day. */
window.FaceGateScanner = (function () {
  const { captureFrame, postJSON, sleep } = window.FaceGate;

  const DEFAULT_INTERVAL_MS = 1200;
  const DEFAULT_IDLE_MS = 120000; // two minutes
  // A scan is a short burst rather than one frame: the face-service needs a few frames to
  // see the head turn, which is what separates a person from a photo of one.
  // About a second and a half of frames: long enough to face the camera and then turn.
  const BURST_FRAMES = 16;
  // About 75 ms between frames. A turn takes a few hundred milliseconds, so a burst this
  // long holds the face looking straight ahead and then several frames of the turn.
  const BURST_GAP_MS = 75;

  function mount(options) {
    const video = options.video;
    const statusEl = options.statusEl;
    const onResult = options.onResult || function () {};
    // The page that owns the camera gets the error itself, not only a sentence, so it can
    // say whether the camera was blocked, missing or busy.
    const onError = options.onError || function () {};
    const onState = options.onState || function () {};
    const stopAfterResult = !!options.stopAfterResult;
    const intervalMs = options.intervalMs || DEFAULT_INTERVAL_MS;
    const idleMs = options.idleMs || DEFAULT_IDLE_MS;

    let stream = null;
    let running = false;
    let busy = false;
    let paused = false;
    let idleTimer = null;

    function setStatus(text, state) {
      if (!statusEl) return;
      statusEl.textContent = text;
      statusEl.dataset.state = state || 'idle';
    }

    function armIdle() {
      clearTimeout(idleTimer);
      if (!running) return;
      idleTimer = setTimeout(() => stop('idle'), idleMs);
    }

    function stop(reason) {
      clearTimeout(idleTimer);
      idleTimer = null;
      running = false;
      if (stream) {
        stream.getTracks().forEach((track) => track.stop());
        stream = null;
      }
      if (video) video.srcObject = null;
      setStatus('Camera off', 'idle');
      onState('off', reason || 'manual');
    }

    async function start() {
      if (running) return true;
      try {
        stream = await window.FaceGate.startCamera(video);
      } catch (err) {
        stream = null;
        setStatus('Camera unavailable', 'error');
        onError(err);
        onState('error', err && err.message ? err.message : 'camera failed');
        return false;
      }
      running = true;
      setStatus('Camera ready', 'ok');
      onState('on');
      armIdle();
      loop();
      return true;
    }

    function pause(value) { paused = !!value; }

    function medianGap(stamps) {
      const gaps = [];
      for (let index = 1; index < stamps.length; index += 1) gaps.push(stamps[index] - stamps[index - 1]);
      if (!gaps.length) return BURST_GAP_MS;
      gaps.sort((a, b) => a - b);
      return Math.max(1, Math.round(gaps[Math.floor(gaps.length / 2)]));
    }

    async function captureBurst() {
      const frames = [];
      const stamps = [];
      for (let index = 0; index < BURST_FRAMES; index += 1) {
        stamps.push(performance.now());
        frames.push(captureFrame(video, 640, 0.7));
        if (index < BURST_FRAMES - 1) await sleep(BURST_GAP_MS);
      }
      // The spacing actually achieved, encoding included: the face-service turns its
      // millisecond budget for "eyes held shut" into a frame count with it, so a slow
      // phone does not get judged by the spacing we asked for.
      return { frames: frames, gapMs: medianGap(stamps) };
    }

    async function scan() {
      if (busy || paused || !running) return null;
      busy = true;
      try {
        const burst = await captureBurst();
        const response = await postJSON('/api/verify', { frames: burst.frames, gap_ms: burst.gapMs });
        const data = response.data || {};
        // An empty frame is not activity: the idle timer only resets when the camera
        // actually saw something it could judge.
        if (data.reason !== 'no_face') armIdle();
        onResult(response, data);
        if (stopAfterResult && response.ok && data.match) stop('result');
        return response;
      } catch (err) {
        // A scan that fails because the camera was stopped is not an error to show.
        if (!running) return null;
        setStatus('Camera or network error', 'error');
        onResult(null, { reason: 'client_error', message: err && err.message ? err.message : '' });
        return null;
      } finally {
        busy = false;
      }
    }

    /* A face that matched but has not turned yet: watch for the turn.

       /api/turn answers turn or no turn for the burst it was given, so the page asks
       repeatedly instead of judging one short window and giving up. Three bursts back to
       back cover about four seconds, which is long enough to read the instruction and
       turn; a person who is still reading when the first burst starts is caught by the
       second or third. The direction arrives with the token, so the page cannot pick the
       one it happens to have on video, and the pass /api/turn returns is the only thing
       /api/record accepts. */
    async function watchTurn(token, direction, options) {
      const step = options || {};
      const tries = step.tries || 2;
      const bursts = step.bursts || 3;
      // After giving up, hold off before the automatic scan starts again: the person needs
      // a moment to read what happened, and firing six more bursts at them fixes nothing.
      const cooldownMs = step.cooldown === undefined ? 6000 : step.cooldown;
      const word = direction === 'left' ? 'left' : 'right';
      // The last answer from the server, so giving up can say what happened.
      let lastMiss = null;
      let frozen = 0;
      try {
        for (let attempt = 1; attempt <= tries; attempt += 1) {
          if (!running) {
            // The camera stopped under us. Say that, instead of leaving the last attempt's
            // message on screen as if the check were still running.
            if (step.onStopped) step.onStopped();
            return null;
          }
          if (step.onTrying) step.onTrying(attempt, word);
          // The ask has only just appeared: give the person a moment to start moving, or
          // the whole burst lands before the head does.
          await sleep(300);
          for (let round = 1; round <= bursts; round += 1) {
            if (!running) {
              if (step.onStopped) step.onStopped();
              return null;
            }
            const burst = await captureBurst();
            let response;
            try {
              response = await postJSON('/api/turn', { token: token, frames: burst.frames, gap_ms: burst.gapMs });
            } catch (err) {
              if (step.onError) step.onError(err);
              return null;
            }
            const data = (response && response.data) || {};
            if (response && response.ok && data.turn) {
              if (step.onTurned) step.onTurned();
              let recorded;
              try {
                recorded = await postJSON('/api/record', { token: data.token });
              } catch (err) {
                if (step.onError) step.onError(err);
                return null;
              }
              if (step.onResult) step.onResult(recorded, (recorded && recorded.data) || {});
              return recorded;
            }
            if (data.reason === 'expired' || data.reason === 'face_service_down') {
              if (step.onError) step.onError(data);
              return null;
            }
            lastMiss = data;
            if (data.reason === 'frozen') {
              // The camera is returning the same number for every frame: no amount of
              // retrying will help, and the person should not be asked to keep turning.
              frozen += 1;
              if (frozen >= 2) {
                if (step.onGiveUp) step.onGiveUp(lastMiss);
                await sleep(cooldownMs);
                return null;
              }
            }
            if (round < bursts) await sleep(120);
          }
          if (step.onMiss) step.onMiss(attempt, tries, lastMiss);
          if (attempt < tries) await sleep(700);
        }
        if (step.onGiveUp) step.onGiveUp(lastMiss);
        await sleep(cooldownMs);
        return null;
      } finally {
        if (step.onDone) step.onDone();
      }
    }

    async function loop() {
      while (running) {
        if (!document.hidden) await scan();
        await sleep(intervalMs);
      }
    }

    function isRunning() { return running; }

    window.addEventListener('pagehide', () => stop('pagehide'));
    document.addEventListener('visibilitychange', () => {
      // A hidden tab is not a place to keep a camera running.
      if (document.hidden && running) stop('hidden');
    });

    return { start, stop, scan, pause, isRunning, setStatus, watchTurn, captureBurst };
  }

  return { mount };
})();
