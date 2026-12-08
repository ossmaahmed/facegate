/* Add-employee page: camera capture or photo upload, both go through the same endpoint. */
(function () {
  const { startCamera, captureFrame, fileToScaledB64, postJSON } = window.FaceGate;

  const video = document.getElementById('video');
  const nameInput = document.getElementById('name');
  const captureBtn = document.getElementById('capture');
  const fileInput = document.getElementById('file');
  const statusEl = document.getElementById('status');
  const statusBox = document.getElementById('camera-status');
  const previewWrap = document.getElementById('preview-wrap');
  const preview = document.getElementById('preview');

  let cameraReady = false;
  let submitting = false;

  function setStatus(text, kind) {
    statusEl.textContent = text;
    statusEl.className = 'alert' + (kind ? ' alert-' + kind : '');
    statusEl.hidden = !text;
  }

  function setCameraStatus(text, state) {
    statusBox.textContent = text;
    statusBox.dataset.state = state || 'idle';
  }

  function showPreview(imageB64) {
    preview.src = 'data:image/jpeg;base64,' + imageB64;
    previewWrap.hidden = false;
  }

  function showCreated(data) {
    const box = document.getElementById('created');
    if (!box) return;
    document.getElementById('created-username').textContent = data.username || '';
    document.getElementById('created-password').textContent = data.password || '';
    box.hidden = false;
    const copy = document.getElementById('created-copy');
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(data.password || '');
        copy.textContent = 'Copied';
        setTimeout(() => { copy.textContent = 'Copy password'; }, 1800);
      } catch (err) {
        copy.textContent = 'Select and copy it';
      }
    };
  }

  function setBusy(busy, label) {
    submitting = busy;
    captureBtn.disabled = busy || !cameraReady;
    captureBtn.textContent = busy ? (label || 'Saving…') : 'Take photo and save';
  }

  async function submit(imageB64, source) {
    if (submitting) return;
    const name = nameInput.value.trim();
    if (!name) {
      setStatus('Enter the employee name first.', 'error');
      nameInput.focus();
      return;
    }
    if (source === 'camera') showPreview(imageB64);
    setBusy(true, source === 'upload' ? 'Uploading…' : 'Saving…');
    setStatus('Saving the face embedding…');
    try {
      const res = await postJSON('/api/enroll', { name, image_b64: imageB64 });
      if (res.ok) {
        setStatus('Saved ' + res.data.name + '. They can check in at the kiosk now.', 'ok');
        showCreated(res.data);
        nameInput.value = '';
        nameInput.focus();
      } else if (res.status === 401) {
        window.location = '/admin/login?next=/enroll';
      } else if (res.status === 422) {
        setStatus(res.data.message || 'No face found in that photo. Try a clearer, front-facing shot.', 'error');
      } else if (res.status === 400) {
        setStatus(res.data.error || 'That image could not be read. Try another photo.', 'error');
      } else if (res.status === 502) {
        setStatus('The face service is not responding. Check that the containers are healthy, then try again.', 'error');
      } else {
        setStatus(res.data.error || 'Saving failed. Please try again.', 'error');
      }
    } catch (err) {
      setStatus('Network error. Check the connection and try again.', 'error');
    } finally {
      setBusy(false);
    }
  }

  captureBtn.addEventListener('click', () => {
    if (!cameraReady) return;
    try {
      submit(captureFrame(video), 'camera');
    } catch (err) {
      setStatus(err.message || 'The camera is not ready yet.', 'error');
    }
  });

  fileInput.addEventListener('change', async () => {
    const file = fileInput.files && fileInput.files[0];
    fileInput.value = '';
    if (!file) return;
    if (!file.type.startsWith('image/')) {
      setStatus('That file is not an image.', 'error');
      return;
    }
    try {
      const scaled = await fileToScaledB64(file);
      showPreview(scaled);
      await submit(scaled, 'upload');
    } catch (err) {
      setStatus(err.message || 'Could not read that image.', 'error');
    }
  });

  (async function boot() {
    try {
      await startCamera(video);
      cameraReady = true;
      captureBtn.disabled = false;
      setCameraStatus('Camera ready', 'ok');
    } catch (err) {
      cameraReady = false;
      captureBtn.disabled = true;
      setCameraStatus('Camera unavailable', 'error');
      const reason = err && err.message ? err.message.replace(/\.?$/, '.') : 'Could not open the camera.';
      setStatus(reason + ' You can still upload a photo instead.', 'warn');
    }
  })();
})();
