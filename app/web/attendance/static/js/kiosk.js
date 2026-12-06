const video = document.getElementById('video');
const button = document.getElementById('scan');
const result = document.getElementById('result');
const camError = document.getElementById('camera-error');
let hideTimer = null;

function showCard(cls, html) {
  result.className = 'card ' + cls;
  result.innerHTML = html;
  result.hidden = false;
  clearTimeout(hideTimer);
  hideTimer = setTimeout(() => { result.hidden = true; }, 8000);
}

function esc(s) {
  const d = document.createElement('div');
  d.textContent = s;
  return d.innerHTML;
}

button.addEventListener('click', async () => {
  button.disabled = true;
  button.textContent = 'Checking...';
  try {
    const r = await postJSON('/api/verify', { image_b64: captureFrame(video) });
    if (r.ok && r.data.match) {
      const verb = r.data.kind === 'check_in' ? 'Checked in' : 'Checked out';
      const late = r.data.late ? '<p class="tag late">Late arrival</p>' : '';
      showCard('ok', '<h2>Welcome, ' + esc(r.data.name) + '</h2><p class="big-text">' + verb + ' at ' + esc(r.data.time) + '</p>' + late);
    } else if (r.ok) {
      const msg = r.data.reason === 'no_face'
        ? 'No face found. Look straight at the camera and try again.'
        : 'Face not recognised. Please try again.';
      showCard('fail', '<h2>Not recognised</h2><p>' + msg + '</p>');
    } else {
      showCard('fail', '<h2>Something went wrong</h2><p>The service is not available. Please try again in a moment.</p>');
    }
  } catch (e) {
    showCard('fail', '<h2>Something went wrong</h2><p>Network error. Please try again.</p>');
  } finally {
    button.disabled = false;
    button.textContent = 'Check in / out';
  }
});

startCamera(video, camError, () => { button.disabled = false; });
