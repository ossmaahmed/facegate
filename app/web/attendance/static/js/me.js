/* The calm page: one number, one sentence, one button.

   Two rules run through this file. Nothing writes itself: the countdown only counts, the
   reminders only change what the page offers, and a punch happens when a finger lands on
   it. And every time on the page is 24-hour, because it is printed from the server's own
   HH:MM and never handed to the browser's locale. */
window.FaceGateMe = (function () {
  const { postJSON, initials } = window.FaceGate;
  const byId = (id) => document.getElementById(id);

  const ICONS = {
    check_in: '<path d="M15 3h4a2 2 0 012 2v14a2 2 0 01-2 2h-4"/><path d="M10 17l5-5-5-5"/><path d="M15 12H3"/>',
    break_start: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    break_end: '<circle cx="12" cy="12" r="9"/><path d="M8 12l3 3 5-6"/>',
    check_out: '<path d="M9 3H5a2 2 0 00-2 2v14a2 2 0 002 2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/>',
  };

  let guide = null;
  let token = null;
  let busy = false;
  let countdownTimer = null;
  let countdownLeft = 0;
  let countdownTotal = 0;
  let pendingKind = null;
  let undoToken = '';
  let undoTimer = null;
  let undoLeft = 0;
  let lastFocus = Date.now();

  function say(text, tone) {
    const el = byId('calm-msg');
    if (!el) return;
    el.textContent = text || '';
    // A failure is not a hint: it is said in the warning colour, where the tap happened.
    el.dataset.tone = text ? (tone || 'plain') : '';
  }

  function clockNow() {
    const now = new Date();
    const pad = (n) => String(n).padStart(2, '0');
    return pad(now.getHours()) + ':' + pad(now.getMinutes());
  }

  /* ---------- painting the card from the server's payload ---------- */

  function paint(next) {
    if (!next) return;
    guide = next;
    const root = byId('calm');
    if (root) root.dataset.state = next.state || '';
    const day = byId('calm-day');
    if (day) day.textContent = next.date_label || '';

    const banner = byId('calm-banner');
    const bannerText = byId('calm-banner-text');
    if (banner) {
      banner.hidden = !next.banner;
      banner.className = 'banner-line' + (next.banner && next.banner.kind === 'muted' ? ' warn' : '');
      if (bannerText) bannerText.textContent = next.banner ? next.banner.text : '';
    }

    const reminder = byId('calm-reminder');
    if (reminder) {
      reminder.hidden = !next.reminder;
      byId('calm-reminder-text').textContent = next.reminder ? next.reminder.text : '';
      byId('calm-reminder-detail').textContent = (next.reminder && next.reminder.detail) || '';
    }

    const clock = byId('calm-clock');
    if (clock) {
      clock.textContent = next.big ? next.big.value : '';
      clock.className = 'calm-clock' + (next.state === 'done' ? ' small' : '');
    }
    const under = byId('calm-under');
    if (under) under.textContent = next.big ? next.big.label : '';
    const line = byId('calm-say');
    if (line) line.textContent = next.say || '';

    const primary = byId('calm-primary');
    if (primary) {
      primary.hidden = !next.primary;
      primary.dataset.kind = next.primary ? next.primary.kind : '';
      byId('calm-primary-label').textContent = next.primary ? next.primary.label : '';
      const icon = primary.querySelector('svg');
      if (icon && next.primary) icon.innerHTML = ICONS[next.primary.kind] || ICONS.check_in;
    }

    const secondary = byId('calm-secondary');
    if (secondary) {
      secondary.innerHTML = '';
      (next.secondary || []).forEach((action) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn btn-2';
        btn.dataset.kind = action.kind;
        btn.textContent = action.label;
        secondary.appendChild(btn);
      });
      secondary.hidden = !(next.secondary || []).length;
    }

    const facts = byId('calm-facts');
    if (facts) {
      facts.innerHTML = '';
      (next.facts || []).forEach((fact) => {
        const span = document.createElement('span');
        span.textContent = fact.k + ' ';
        const b = document.createElement('b');
        b.className = 'num';
        b.textContent = fact.v;
        span.appendChild(b);
        facts.appendChild(span);
      });
    }

    const fixLink = byId('calm-fix');
    if (fixLink) fixLink.hidden = next.state === 'idle';
    const leaveLink = byId('calm-leave');
    if (leaveLink) {
      leaveLink.hidden = !(next.links || []).some((l) => l.action === 'leave');
    }

    if (next.countdown) startCountdown(next.countdown.seconds_left, next.countdown.total_seconds);
    else stopCountdown();
  }

  function startCountdown(left, total) {
    countdownLeft = Math.max(0, left | 0);
    countdownTotal = Math.max(1, total | 0);
    const bar = byId('calm-bar');
    if (bar) bar.hidden = false;
    tickCountdown();
    if (countdownTimer) clearInterval(countdownTimer);
    // A counter, nothing else. It never records the end of a break.
    countdownTimer = setInterval(tickCountdown, 1000);
  }

  function tickCountdown() {
    const fill = byId('calm-bar-fill');
    if (fill) {
      const pct = Math.max(0, Math.min(100, (countdownLeft / countdownTotal) * 100));
      fill.style.width = pct.toFixed(1) + '%';
    }
    if (countdownLeft <= 0) {
      stopCountdown();
      return;
    }
    countdownLeft -= 1;
    const clock = byId('calm-clock');
    if (clock && guide && guide.state === 'break') {
      const m = Math.floor(countdownLeft / 60);
      const s = countdownLeft % 60;
      clock.textContent = String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0');
    }
  }

  function stopCountdown() {
    if (countdownTimer) clearInterval(countdownTimer);
    countdownTimer = null;
    const bar = byId('calm-bar');
    if (bar) bar.hidden = true;
  }

  async function refresh() {
    try {
      const res = await fetch('/api/me/today', { headers: { Accept: 'application/json' } });
      const data = await res.json();
      if (data && data.guide) paint(data.guide);
    } catch (err) {
      /* A failed repaint leaves the last good card on screen, which is still true. */
    }
  }

  /* ---------- the camera opens where the tap happened ---------- */

  let scanner = null;
  let wantedKind = null;
  let watching = false;
  let cameraError = null;

  function cameraProblem() {
    if (!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)) {
      return 'The camera needs the page on localhost or https. Open it there, or use the kiosk at the entrance.';
    }
    return '';
  }

  // The four ways a camera fails, said in words instead of one shrug, with the browser's
  // own words after them so a screenshot of the page says exactly what happened.
  function cameraFailure(err) {
    const name = (err && err.name) || '';
    const text = (err && err.message) || '';
    let sentence = 'The camera did not start. Check the browser permission, or use the kiosk at the entrance.';
    if (name === 'NotAllowedError' || name === 'PermissionDeniedError' || /permission|denied/i.test(text)) {
      sentence = 'The browser blocked the camera. Allow it for this site, then tap again.';
    } else if (name === 'NotFoundError' || name === 'DevicesNotFoundError' || /not found|no device/i.test(text)) {
      sentence = 'No camera on this device. Use the kiosk at the entrance.';
    } else if (name === 'NotReadableError' || name === 'TrackStartError' || /could not start|in use|busy/i.test(text)) {
      sentence = 'The camera is in use by another app. Close it, then tap again.';
    } else if (name === 'OverconstrainedError' || name === 'ConstraintNotSatisfiedError') {
      sentence = 'This camera cannot give the picture the check needs. Try another browser.';
    }
    const detail = [name, text].filter(Boolean).join(': ');
    return detail ? sentence + ' (' + detail + ')' : sentence;
  }

  function cameraButton(live) {
    const stop = byId('calm-camera-stop');
    if (stop) stop.textContent = live ? 'Stop camera' : 'Close';
  }

  /* The panel opens only once a stream is live, so it can never sit there saying
     "Camera off". If the camera fails, the reason appears under the button that was
     tapped, and the panel stays shut. */
  async function openCamera() {
    const problem = cameraProblem();
    if (problem) {
      say(problem);
      return false;
    }
    cameraError = null;
    say('Look at the camera to confirm it is you');
    scanner = window.FaceGateScanner.mount({
      video: byId('video'),
      statusEl: byId('camera-status'),
      stopAfterResult: true,
      onError: (err) => { cameraError = err; },
      onState: (state) => {
        if (state === 'off' && !busy) closeCamera();
        if (state === 'error') cameraButton(false);
      },
      onResult: handleScan,
    });
    const live = await scanner.start();
    if (!live) {
      if (scanner) scanner.stop('failed');
      scanner = null;
      const slot = byId('calm-camera');
      if (slot) slot.hidden = true;
      if (window.console) {
        window.console.warn('camera did not start:', (cameraError && cameraError.name) || 'error',
                            (cameraError && cameraError.message) || '');
      }
      say(cameraFailure(cameraError), 'warn');
      return false;
    }
    const slot = byId('calm-camera');
    if (slot) slot.hidden = false;
    cameraButton(true);
    say('Look at the camera to confirm it is you');
    return true;
  }

  let closing = false;

  function closeCamera() {
    // Stopping the scanner fires its own "off" state, which lands back here: without this
    // guard the two would call each other for ever.
    if (closing) return;
    closing = true;
    if (scanner) scanner.stop('manual');
    scanner = null;
    window.FaceGate.stopStream(byId('video'));
    const slot = byId('calm-camera');
    if (slot) slot.hidden = true;
    cameraButton(false);
    const status = byId('camera-status');
    if (status) {
      status.textContent = 'Camera off';
      status.dataset.state = 'idle';
    }
    closing = false;
    say('');
  }

  function handleScan(response, data) {
    if (!response) {
      say('The check did not go through. Try again.');
      return;
    }
    if (response.status === 401) {
      window.location = '/login?next=/me';
      return;
    }
    if (response.ok && data.match && data.token) {
      token = data.token;
      const kind = wantedKind;
      wantedKind = null;
      closeCamera();
      punch(kind, false);
      return;
    }
    if (data.reason === 'turn_needed') {
      watchTurn(data.token, data.direction);
      return;
    }
    if (data.reason === 'face_service_down' || response.status === 502) {
      say('The face check is not answering. Use the kiosk at the entrance.');
      return;
    }
    say(reasonText(data.reason));
  }

  function watchTurn(liveToken, direction) {
    if (watching || !scanner || !liveToken) return;
    watching = true;
    scanner.pause(true);
    const ask = 'Turn your head to your ' + (direction === 'left' ? 'left' : 'right') + '.';
    say(ask);
    scanner.watchTurn(liveToken, direction, {
      tries: 2,
      onTrying: () => say(ask),
      onTurned: (turned) => {
        watching = false;
        token = turned || liveToken;
        const kind = wantedKind;
        wantedKind = null;
        closeCamera();
        punch(kind, false);
      },
      onMiss: () => say("Didn't catch the turn. Turn a little further and hold it."),
      onGiveUp: () => {
        watching = false;
        scanner.pause(false);
        say('No turn seen. Tap the button to try again.');
      },
      onStopped: () => { watching = false; closeCamera(); },
      onError: () => { watching = false; say('The turn check did not go through. Try again.'); },
    });
  }

  function reasonText(reason) {
    if (reason === 'not_you') return 'That is not the face on file for this account.';
    if (reason === 'no_face' || reason === 'no_face_found') {
      return 'No face in the picture. Look at the camera and try again.';
    }
    return 'Look at the camera to confirm it is you';
  }

  /* ---------- the punch itself ---------- */

  async function punch(kind, confirm) {
    if (!kind || busy) return;
    busy = true;
    const primary = byId('calm-primary');
    if (primary) primary.disabled = true;
    setSecondaryDisabled(true);
    try {
      const res = await postJSON('/api/punch', { token: token || undefined, kind: kind, confirm: !!confirm });
      const data = (res && res.data) || {};
      if (data.confirm) {
        askGuard(kind, data.guard || {});
        return;
      }
      if (!data.ok) {
        say(data.message || 'That did not go through. Try again.');
        token = null;
        return;
      }
      token = null;
      showReceipt(data.receipt, data.undo_token);
      if (data.guide) paint(data.guide);
      else refresh();
    } finally {
      busy = false;
      if (primary) primary.disabled = false;
      setSecondaryDisabled(false);
    }
  }

  /* ---------- the question before an odd punch ---------- */

  function askGuard(kind, guard) {
    pendingKind = kind;
    const sheet = byId('guard');
    byId('guard-title').textContent = guard.title || 'Are you sure?';
    byId('guard-sub').textContent = guard.chip || '';
    byId('guard-body').textContent = guard.body || '';
    byId('guard-chip').textContent = '';
    byId('guard-chip').hidden = true;
    byId('guard-cancel').textContent = guard.cancel || 'Cancel';
    byId('guard-confirm').textContent = guard.confirm || 'Yes';
    byId('guard-foot').textContent = guard.footnote || '';
    sheet.hidden = false;
  }

  function closeGuard() {
    byId('guard').hidden = true;
    pendingKind = null;
  }

  /* ---------- the receipt, with the undo it still offers ---------- */

  function showReceipt(receipt, undo) {
    if (!receipt) return;
    say('');
    undoToken = undo || '';
    byId('receipt-title').textContent = receipt.verb || 'Recorded';
    byId('receipt-sub').textContent = receipt.date_label || '';
    byId('receipt-time').textContent = receipt.time || '';
    byId('receipt-line').textContent = receipt.line || '';
    const undoBtn = byId('receipt-undo');
    undoBtn.hidden = !undoToken;
    byId('receipt').hidden = false;
    undoLeft = 60;
    if (undoTimer) clearInterval(undoTimer);
    undoTimer = setInterval(() => {
      undoLeft -= 1;
      byId('receipt-count').textContent = undoLeft > 0 ? 'Undo stays open for ' + undoLeft + ' seconds.' : 'The undo window has closed.';
      if (undoLeft <= 0) {
        clearInterval(undoTimer);
        undoBtn.hidden = true;
      }
    }, 1000);
  }

  function closeReceipt() {
    byId('receipt').hidden = true;
    if (undoTimer) clearInterval(undoTimer);
    undoTimer = null;
  }

  async function undoPunch() {
    if (!undoToken) return;
    const res = await postJSON('/api/punch/undo', { token: undoToken });
    const data = (res && res.data) || {};
    if (data.ok) {
      undoToken = '';
      closeReceipt();
      say(data.message || 'That punch was taken back.');
      refresh();
    } else {
      say(data.message || 'The undo window has closed.');
    }
  }

  /* ---------- asking to leave early ---------- */

  function openLeaveSheet() {
    const sheet = byId('leave-sheet');
    byId('leave-early-msg').textContent = '';
    if (guide && guide.shift_end_24) {
      const field = byId('leave-at');
      if (field && !field.value) field.value = guide.shift_end_24;
    }
    sheet.hidden = false;
    const field = byId('leave-at');
    if (field) field.focus();
  }

  async function sendLeave(event) {
    event.preventDefault();
    const at = (byId('leave-at').value || '').trim();
    if (!/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(at)) {
      byId('leave-early-msg').textContent = 'Write the time as HH:MM, for example 15:30.';
      return;
    }
    const res = await postJSON('/api/me/early-leave', {
      leave_at: at,
      reason: byId('leave-reason').value,
      note: byId('leave-early-note').value || '',
    });
    const data = (res && res.data) || {};
    if (data.ok) {
      byId('leave-sheet').hidden = true;
      if (data.guide) paint(data.guide);
      say(data.message || 'Asked. The owner has not answered yet.');
    } else {
      byId('leave-early-msg').textContent = data.message || 'That did not go through.';
    }
  }

  /* ---------- fixing a punch ---------- */

  let fixTarget = null;

  function openFix(punchId, when, kind, label) {
    fixTarget = punchId;
    // The words on the page, not the code's own name for the punch.
    const what = label || { check_in: 'Check in', break_start: 'Start break',
                            break_end: 'End break', check_out: 'Check out' }[kind] || 'Punch';
    byId('fix-sub').textContent = when ? what + ' at ' + when : '';
    byId('fix-msg').textContent = '';
    byId('fix-sheet').hidden = false;
  }

  async function sendFix(event) {
    event.preventDefault();
    if (!fixTarget) return;
    const picked = document.querySelector('input[name="reason"]:checked');
    const res = await postJSON('/api/me/fix', {
      punch_id: fixTarget,
      reason: picked ? picked.value : '',
      note: byId('fix-note').value || '',
    });
    const data = (res && res.data) || {};
    if (data.ok) {
      byId('fix-sheet').hidden = true;
      say(data.message || 'Asked. The owner has not answered yet.');
      // On the punches page the row itself has to say "Asked", and that list is painted by
      // the server: reload it. On the card, a repaint is enough.
      if (byId('calm')) refresh();
      else window.location.reload();
    } else {
      byId('fix-msg').textContent = data.message || 'That did not go through.';
    }
  }

  /* ---------- days off ---------- */

  /* A request still waiting can be changed or taken back, from the days-off page. */
  async function withdrawLeave(id) {
    const res = await postJSON('/api/leave/' + id + '/withdraw', {});
    const data = (res && res.data) || {};
    const msg = byId('leave-msg');
    if (data.ok) {
      window.location.reload();
      return;
    }
    if (msg) msg.textContent = data.message || 'That did not go through.';
  }

  async function editLeave(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const id = form.dataset.form;
    const res = await postJSON('/api/leave/' + id + '/edit', {
      day: (form.querySelector('input[name="day"]') || {}).value || '',
      note: (form.querySelector('input[name="note"]') || {}).value || '',
    });
    const data = (res && res.data) || {};
    const msg = byId('leave-msg');
    if (data.ok) {
      window.location.reload();
      return;
    }
    if (msg) msg.textContent = data.message || 'That did not change.';
  }

  async function sendDayOff(event) {
    event.preventDefault();
    const day = byId('leave-day').value;
    const res = await postJSON('/api/leave', { day: day, note: byId('leave-note').value || '' });
    const data = (res && res.data) || {};
    if (data.ok) {
      byId('leave-msg').textContent = data.message || 'Asked.';
      window.location.reload();
    } else {
      byId('leave-msg').textContent = data.message || 'That did not go through.';
    }
  }

  /* ---------- the clock and the tab, never a record ---------- */

  function tickClock() {
    if (!guide) return;
    const clock = byId('calm-clock');
    if (!clock) return;
    if (guide.state === 'idle' || guide.state === 'in') clock.textContent = clockNow();
  }

  function setTitle() {
    if (!guide) return;
    const bits = { idle: 'Not checked in', in: 'Checked in', break: 'On break', done: 'Day complete' };
    document.title = (bits[guide.state] || 'My attendance') + ' - FaceGate';
  }

  function setSecondaryDisabled(value) {
    const secondary = byId('calm-secondary');
    if (!secondary) return;
    Array.from(secondary.querySelectorAll('button')).forEach((el) => { el.disabled = value; });
  }

  async function startPunch(kind) {
    if (!kind || busy) return;
    wantedKind = kind;
    if (!scanner) {
      const ok = await openCamera();
      if (!ok) return;
    }
    scanner.scan();
  }

  function wire() {
    const primary = byId('calm-primary');
    if (primary) {
      primary.addEventListener('click', () => startPunch(primary.dataset.kind));
    }
    const secondary = byId('calm-secondary');
    if (secondary) {
      secondary.addEventListener('click', (event) => {
        const btn = event.target.closest('button[data-kind]');
        if (btn) startPunch(btn.dataset.kind);
      });
    }
    const stop = byId('calm-camera-stop');
    if (stop) stop.addEventListener('click', () => { closeCamera(); say(''); });
    // "Fix a punch" is a plain link to the punches page now: the punches have a page of
    // their own, and the week and the days off sit beside it in the sidebar.
    const leave = byId('calm-leave');
    if (leave) leave.addEventListener('click', (event) => { event.preventDefault(); openLeaveSheet(); });
    const guardCancel = byId('guard-cancel');
    if (guardCancel) guardCancel.addEventListener('click', closeGuard);
    const guardConfirm = byId('guard-confirm');
    if (guardConfirm) {
      guardConfirm.addEventListener('click', () => {
        const kind = pendingKind;
        closeGuard();
        if (kind) punch(kind, true);
      });
    }
    const receiptDone = byId('receipt-done');
    if (receiptDone) receiptDone.addEventListener('click', () => { closeReceipt(); refresh(); });
    const receiptUndo = byId('receipt-undo');
    if (receiptUndo) receiptUndo.addEventListener('click', undoPunch);
    const fixCancel = byId('fix-cancel');
    if (fixCancel) fixCancel.addEventListener('click', () => { byId('fix-sheet').hidden = true; });
    const fixForm = byId('fix-form');
    if (fixForm) fixForm.addEventListener('submit', sendFix);
    document.querySelectorAll('#punch-list [data-fix]').forEach((btn) => {
      btn.addEventListener('click', () => openFix(btn.dataset.fix, btn.dataset.when,
                                                  btn.dataset.kind, btn.dataset.label));
    });
    const leaveCancel = byId('leave-cancel');
    if (leaveCancel) leaveCancel.addEventListener('click', () => { byId('leave-sheet').hidden = true; });
    const leaveForm = byId('leave-early-form');
    if (leaveForm) leaveForm.addEventListener('submit', sendLeave);
    const dayOff = byId('leave-form');
    if (dayOff) dayOff.addEventListener('submit', sendDayOff);
    document.querySelectorAll('#leave-list form[data-form]').forEach((form) => {
      form.addEventListener('submit', editLeave);
    });
    const leaveList = byId('leave-list');
    if (leaveList) {
      leaveList.addEventListener('click', (event) => {
        const edit = event.target.closest('[data-edit]');
        const discard = event.target.closest('[data-discard]');
        const cancel = event.target.closest('[data-cancel]');
        if (edit) {
          const form = byId('leave-edit-' + edit.dataset.edit);
          if (form) form.hidden = !form.hidden;
        } else if (discard) {
          const form = byId('leave-edit-' + discard.dataset.discard);
          if (form) form.hidden = true;
        } else if (cancel) {
          withdrawLeave(cancel.dataset.cancel);
        }
      });
    }
    // A time field typed by hand: 9:5 becomes 09:05 without the browser's locale clock.
    const at = byId('leave-at');
    if (at) {
      at.addEventListener('blur', () => {
        const m = at.value.trim().match(/^(\d{1,2}):?(\d{2})?$/);
        if (!m) return;
        const h = Math.min(23, parseInt(m[1], 10));
        const mm = Math.min(59, parseInt(m[2] || '0', 10));
        at.value = String(h).padStart(2, '0') + ':' + String(mm).padStart(2, '0');
      });
    }
  }

  function init() {
    wire();
    // Said before the tap, not after it: a device with no camera should not look ready.
    const problem = cameraProblem();
    if (problem) say(problem);
    setTitle();
    tickClock();
    setInterval(tickClock, 15000);
    // The card repaints itself every half minute so the clock moving into a break window
    // shows up without a reload, and a tab coming back into focus asks once. A page
    // without the card has nothing to repaint, so it does not ask.
    if (!byId('calm')) return;
    setInterval(() => { if (document.visibilityState === 'visible') refresh(); }, 30000);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible' && Date.now() - lastFocus > 5000) {
        lastFocus = Date.now();
        refresh();
      }
    });
    // The card is already on screen, painted by the server. This reads the same payload
    // back so the countdown and the repaints work from the numbers the server sent.
    const seed = byId('calm-data');
    if (seed && byId('calm')) {
      try {
        paint(JSON.parse(seed.textContent));
      } catch (err) {
        /* The server's own markup stands on its own. */
      }
    }
  }

  return { init: init, paint: paint, refresh: refresh };
})();

document.addEventListener('DOMContentLoaded', () => window.FaceGateMe.init());
