const video = document.getElementById('video');
const captureBtn = document.getElementById('capture');
const fileInput = document.getElementById('file');
const nameInput = document.getElementById('name');
const statusEl = document.getElementById('status');
const camError = document.getElementById('camera-error');

function setStatus(text, cls) {
  statusEl.textContent = text;
  statusEl.className = 'msg ' + (cls || '');
  statusEl.hidden = false;
}

async function submit(imageB64) {
  const name = nameInput.value.trim();
  if (!name) { setStatus('Enter the employee name first.', 'error'); return; }
  captureBtn.disabled = true;
  setStatus('Enrolling...');
  try {
    const r = await postJSON('/api/enroll', { name, image_b64: imageB64 });
    if (r.ok) {
      setStatus('Enrolled ' + r.data.name + '. You can enroll another person.', 'ok');
      nameInput.value = '';
    } else if (r.status === 401) {
      window.location = '/admin/login?next=/enroll';
    } else if (r.status === 422) {
      setStatus(r.data.message || 'No face found in the photo.', 'error');
    } else {
      setStatus(r.data.error || 'Enrollment failed.', 'error');
    }
  } catch (e) {
    setStatus('Network error. Try again.', 'error');
  } finally {
    captureBtn.disabled = false;
  }
}

captureBtn.addEventListener('click', () => submit(captureFrame(video)));
fileInput.addEventListener('change', async () => {
  if (fileInput.files[0]) { await submit(await fileToB64(fileInput.files[0])); fileInput.value = ''; }
});
startCamera(video, camError, () => { captureBtn.disabled = false; });
