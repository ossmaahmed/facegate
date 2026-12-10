/* Add-employee page: pick a photo from anywhere and save it with the person.

   The photo is the face the camera compares against, so it goes through the same
   endpoint and the same quality gate as the avatar panel on the employee row: the
   employee is only created if the photo is usable. A photo that is refused creates
   nobody and says why, so the form is never left half done. */
(function () {
  const { startCamera, stopStream, captureFrame, fileToScaledB64, postJSON } = window.FaceGate;

  const video = document.getElementById('video');
  const nameInput = document.getElementById('name');
  const fileInput = document.getElementById('file');
  const pickBtn = document.getElementById('pick');
  const pickName = document.getElementById('pick-name');
  const pickLabel = document.getElementById('pick-label');
  const removeBtn = document.getElementById('pick-remove');
  const saveBtn = document.getElementById('save');
  const useCameraBtn = document.getElementById('use-camera');
  const cameraFrame = document.getElementById('camera-frame');
  const cameraActions = document.getElementById('camera-actions');
  const captureBtn = document.getElementById('capture');
  const statusEl = document.getElementById('status');
  const statusBox = document.getElementById('camera-status');
  const previewWrap = document.getElementById('preview-wrap');
  const preview = document.getElementById('preview');
  const previewName = document.getElementById('preview-name');

  let cameraReady = false;
  let cameraAsked = false;
  let submitting = false;
  let picked = null;

  function setStatus(text, kind) {
    statusEl.textContent = text;
    statusEl.className = 'alert' + (kind ? ' alert-' + kind : '');
    statusEl.hidden = !text;
  }

  function setCameraStatus(text, state) {
    statusBox.textContent = text;
    statusBox.dataset.state = state || 'idle';
  }

  function showPreview(imageB64, label) {
    preview.src = 'data:image/jpeg;base64,' + imageB64;
    previewWrap.hidden = false;
    if (previewName) previewName.textContent = label || 'Chosen photo';
  }

  function clearPhoto() {
    picked = null;
    preview.removeAttribute('src');
    previewWrap.hidden = true;
    saveBtn.disabled = true;
    fileInput.value = '';
    if (pickName) { pickName.textContent = 'No photo chosen yet.'; pickName.hidden = false; }
    if (pickLabel) pickLabel.textContent = 'Choose a photo';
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
    saveBtn.disabled = busy || !picked;
    saveBtn.textContent = busy ? (label || 'Saving…') : 'Add employee';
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
    if (source === 'camera') showPreview(imageB64, 'Photo just taken');
    setBusy(true, 'Saving…');
    setStatus('Saving the face embedding…');
    try {
      const res = await postJSON('/api/enroll', { name, image_b64: imageB64 });
      if (res.ok) {
        setStatus('Saved ' + res.data.name + '. They can check in at the kiosk now.', 'ok');
        showCreated(res.data);
        nameInput.value = '';
        nameInput.focus();
        clearPhoto();
        stopCamera();
      } else if (res.status === 401) {
        window.location = '/admin/login?next=/enroll';
      } else if (res.status === 422) {
        // Nothing was created: the photo is the reason, so keep it on screen and let
        // him pick another one instead of retyping the name.
        setStatus(res.data.message || 'No face found in that photo. Try a clearer, front-facing shot.', 'error');
      } else if (res.status === 400) {
        setStatus(res.data.error || 'That image could not be read. Try another photo.', 'error');
      } else if (res.status === 502) {
        setStatus('The face service is not responding, so nothing was saved. Check that the containers are healthy, then try again.', 'error');
      } else {
        setStatus(res.data.error || 'Saving failed. Please try again.', 'error');
      }
    } catch (err) {
      setStatus('Network error. Nothing was saved.', 'error');
    } finally {
      setBusy(false);
    }
  }

  saveBtn.addEventListener('click', () => {
    if (!picked) {
      setStatus('Choose a photo first.', 'error');
      fileInput.focus();
      return;
    }
    submit(picked, 'upload');
  });

  // One target for the picker: the button. The input itself is hidden, so a stray click
  // on the field around it cannot open the dialog.
  pickBtn.addEventListener('click', () => fileInput.click());

  removeBtn.addEventListener('click', () => {
    clearPhoto();
    setStatus('');
  });

  fileInput.addEventListener('change', async () => {
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    if (!file.type.startsWith('image/')) {
      setStatus('That file is not an image.', 'error');
      fileInput.value = '';
      return;
    }
    try {
      const scaled = await fileToScaledB64(file);
      if (!cameraFrame.hidden) closeCamera();
      // Choosing again replaces the selection; nothing keeps two photos for one person.
      picked = scaled;
      showPreview(scaled, file.name || 'Chosen photo');
      saveBtn.disabled = false;
      setStatus('');
      // The chosen file is named in the preview block; the picker row keeps the button only.
      if (pickName) { pickName.textContent = ''; pickName.hidden = true; }
      if (pickLabel) pickLabel.textContent = 'Choose a different photo';
    } catch (err) {
      setStatus(err.message || 'Could not read that image.', 'error');
    }
    // Emptied so picking the same file again still counts as a change.
    fileInput.value = '';
  });

  function stopCamera() {
    stopStream(video);
    cameraReady = false;
    if (captureBtn) captureBtn.disabled = true;
    if (statusBox) setCameraStatus('Camera off', 'idle');
  }

  async function openCamera() {
    cameraFrame.hidden = false;
    cameraActions.hidden = false;
    useCameraBtn.textContent = 'Hide the camera';
    setCameraStatus('Starting camera…', 'idle');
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
      setStatus(reason + ' Pick a photo instead.', 'warn');
    }
  }

  function closeCamera() {
    // Backing out of the camera has to put the light out, not just hide the picture.
    stopCamera();
    cameraFrame.hidden = true;
    cameraActions.hidden = true;
    useCameraBtn.textContent = "Use this computer's camera instead";
  }

  useCameraBtn.addEventListener('click', () => {
    if (!cameraFrame.hidden) {
      closeCamera();
      return;
    }
    cameraAsked = true;
    openCamera();
  });

  // Leaving the page with the camera on would leave the light on until the browser
  // gets round to it, so stop it on the way out.
  window.addEventListener('pagehide', stopCamera);
  window.addEventListener('beforeunload', stopCamera);

  captureBtn.addEventListener('click', () => {
    if (!cameraReady) return;
    try {
      submit(captureFrame(video), 'camera');
    } catch (err) {
      setStatus(err.message || 'The camera is not ready yet.', 'error');
    }
  });
})();
