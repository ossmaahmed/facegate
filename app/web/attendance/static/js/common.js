/* Small helpers shared by every page. No build step, no dependencies. */
window.FaceGate = (function () {
  function getCookie(name) {
    const match = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
    return match ? decodeURIComponent(match[1]) : '';
  }

  async function postJSON(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('csrftoken') },
      body: JSON.stringify(body || {}),
      credentials: 'same-origin',
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* empty or non-JSON body */ }
    return { status: res.status, ok: res.ok, data };
  }

  async function getJSON(url) {
    const res = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
    let data = {};
    try { data = await res.json(); } catch (e) { /* ignore */ }
    return { status: res.status, ok: res.ok, data };
  }

  function esc(value) {
    const div = document.createElement('div');
    div.textContent = value == null ? '' : String(value);
    return div.innerHTML;
  }

  function initials(name) {
    const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return '?';
    if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
    return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
  }

  function hue(name) {
    let sum = 0;
    for (const ch of String(name || '')) sum += ch.charCodeAt(0);
    return (sum * 37) % 360;
  }

  /* Stop whatever this element is showing. A stream nobody stopped is a camera light
     that stays on, so every path that finishes with a camera goes through here. */
  function stopStream(video) {
    if (!video || !video.srcObject) return;
    video.srcObject.getTracks().forEach((track) => track.stop());
    video.srcObject = null;
  }

  /* Resolves with the MediaStream, rejects with a readable Error. */
  async function startCamera(video) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error('This browser cannot open a camera. Use Chrome, Edge or Firefox on localhost or HTTPS.');
    }
    // One stream per element: asking twice used to leave the first one running.
    stopStream(video);
    const stream = await navigator.mediaDevices.getUserMedia({
      /* Ask for 720p instead of whatever the browser defaults to: sharper faces at the
         same inference cost, and a 16:9 picture that matches the kiosk frame. */
      video: {
        facingMode: 'user',
        width: { ideal: 1280 },
        height: { ideal: 720 },
        aspectRatio: { ideal: 16 / 9 },
      },
      audio: false,
    });
    video.srcObject = stream;
    await video.play();
    if (!video.videoWidth) {
      await new Promise((resolve) => video.addEventListener('loadedmetadata', resolve, { once: true }));
    }
    return stream;
  }

  /* Current frame as base64 JPEG, downscaled so inference stays fast. */
  function captureFrame(video, maxWidth = 800, quality = 0.85) {
    if (!video.videoWidth) throw new Error('The camera is not ready yet.');
    const scale = Math.min(1, maxWidth / video.videoWidth);
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(video.videoWidth * scale);
    canvas.height = Math.round(video.videoHeight * scale);
    canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL('image/jpeg', quality).split(',')[1];
  }

  /* Uploaded photos are downscaled in the browser: a 12 MP phone photo is far more
     than the face model needs, and the server rejects oversized bodies outright. */
  function fileToScaledB64(file, maxSize = 1280, quality = 0.88) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error('Could not read that file.'));
      reader.onload = () => {
        const img = new Image();
        img.onerror = () => reject(new Error('That file is not an image.'));
        img.onload = () => {
          const scale = Math.min(1, maxSize / Math.max(img.width, img.height));
          const canvas = document.createElement('canvas');
          canvas.width = Math.round(img.width * scale);
          canvas.height = Math.round(img.height * scale);
          canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
          resolve(canvas.toDataURL('image/jpeg', quality).split(',')[1]);
        };
        img.src = String(reader.result);
      };
      reader.readAsDataURL(file);
    });
  }

  /* Every stream on the page, stopped. Registered once here so that no page can forget:
     a stream nobody stopped is a camera light that stays on. */
  function stopAllStreams() {
    document.querySelectorAll('video, audio').forEach((el) => stopStream(el));
  }
  window.addEventListener('pagehide', stopAllStreams);
  window.addEventListener('beforeunload', stopAllStreams);

  function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

  return { getCookie, postJSON, getJSON, esc, initials, hue, startCamera, stopStream,
           stopAllStreams, captureFrame, fileToScaledB64, sleep };
})();
