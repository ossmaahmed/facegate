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
  // A scan is a short burst rather than one frame: the face-service needs a few frames
  // to see a blink, which is what separates a person from a photo of one.
  const BURST_FRAMES = 8;
  const BURST_GAP_MS = 220;

  function mount(options) {
    const video = options.video;
    const statusEl = options.statusEl;
    const onResult = options.onResult || function () {};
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

    async function captureBurst() {
      const frames = [];
      for (let index = 0; index < BURST_FRAMES; index += 1) {
        frames.push(captureFrame(video, 640, 0.7));
        if (index < BURST_FRAMES - 1) await sleep(BURST_GAP_MS);
      }
      return frames;
    }

    async function scan() {
      if (busy || paused || !running) return null;
      busy = true;
      try {
        const frames = await captureBurst();
        const response = await postJSON('/api/verify', { frames: frames });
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

    return { start, stop, scan, pause, isRunning, setStatus };
  }

  return { mount };
})();
