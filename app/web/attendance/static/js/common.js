function getCookie(name) {
  const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
  return m ? decodeURIComponent(m[1]) : '';
}

async function postJSON(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('csrftoken') },
    body: JSON.stringify(body || {}),
    credentials: 'same-origin',
  });
  let data = {};
  try { data = await res.json(); } catch (e) {}
  return { status: res.status, ok: res.ok, data };
}

async function startCamera(video, errorEl, onReady) {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    errorEl.textContent = 'Camera is not available. Open this page over HTTPS (or localhost) in a browser that supports the camera.';
    errorEl.hidden = false;
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } },
      audio: false,
    });
    video.srcObject = stream;
    await video.play();
    onReady();
  } catch (e) {
    errorEl.textContent = 'Could not open the camera: ' + e.name + '. Allow camera access and reload.';
    errorEl.hidden = false;
  }
}

// Grab the current video frame as a base64 JPEG (no data-URL prefix), max 800px wide.
function captureFrame(video) {
  const scale = Math.min(1, 800 / video.videoWidth);
  const canvas = document.createElement('canvas');
  canvas.width = Math.round(video.videoWidth * scale);
  canvas.height = Math.round(video.videoHeight * scale);
  canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL('image/jpeg', 0.9).split(',')[1];
}

function fileToB64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1]);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}
