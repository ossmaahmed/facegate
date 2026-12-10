/* The punch panel, the question before an odd punch, and the receipt.

   One rule from the server down: the person chooses what the punch is. The face (or the
   sign-in) only says who they are. This file never decides a punch by the clock: it draws
   the buttons the server sent, posts the one that was tapped, and shows what came back. */
window.FaceGatePunch = (function () {
  const { postJSON, initials } = window.FaceGate;

  function byId(id) { return document.getElementById(id); }

  function create(options) {
    const opts = options || {};
    const onPanel = opts.onPanel || function () {};
    const onMessage = opts.onMessage || function () {};

    const panel = byId(opts.panelId || 'punch-panel');
    const idle = byId(opts.idleId || 'punch-idle');
    const initialsEl = byId('panel-initials');
    const nameEl = byId('panel-name');
    const dateEl = byId('panel-date');
    const badgeEl = byId('panel-badge');
    const badgeText = byId('panel-badge-text');
    const stateLine = byId('panel-state-line');
    const primaryBtn = byId('punch-primary');
    const secondaryWrap = byId('punch-secondary');
    const noteEl = byId('panel-note');
    const shiftEl = byId('panel-shift');
    const breakEl = byId('panel-break');

    const guard = byId('guard');
    const guardInitials = byId('guard-initials');
    const guardTitle = byId('guard-title');
    const guardSub = byId('guard-sub');
    const guardBody = byId('guard-body');
    const guardChip = byId('guard-chip');
    const guardCancel = byId('guard-cancel');
    const guardConfirm = byId('guard-confirm');
    const guardFoot = byId('guard-foot');

    const receipt = byId('receipt');
    const receiptInitials = byId('receipt-initials');
    const receiptTitle = byId('receipt-title');
    const receiptSub = byId('receipt-sub');
    const receiptTime = byId('receipt-time');
    const receiptLine = byId('receipt-line');
    const receiptUndo = byId('receipt-undo');
    const receiptDone = byId('receipt-done');
    const receiptCount = byId('receipt-count');

    let token = null;
    let busy = false;
    let pendingKind = null;
    let undoTimer = null;
    let undoLeft = 0;
    let lastPanel = null;

    function badgeClass(kind) {
      const map = {
        ok: 'badge badge-ok', info: 'badge badge-info', warn: 'badge badge-warn',
        muted: 'badge badge-muted', rest: 'badge badge-muted', late: 'badge badge-late',
      };
      return map[kind] || 'badge badge-info';
    }

    function paint(current) {
      lastPanel = current;
      if (!current || !panel) return;
      if (initialsEl) initialsEl.textContent = current.initials || initials(current.name || '');
      if (nameEl) nameEl.textContent = current.name || '';
      if (dateEl) dateEl.textContent = current.date_label || '';
      if (badgeEl) badgeEl.className = badgeClass(current.badge_kind);
      if (badgeText) badgeText.textContent = current.badge || '';
      if (stateLine) stateLine.textContent = current.state_line || '';
      if (shiftEl) shiftEl.textContent = current.shift || '—';
      if (breakEl) breakEl.textContent = current.break_window || 'None set';
      if (noteEl) noteEl.textContent = current.note || '';
      if (primaryBtn) {
        if (current.primary) {
          primaryBtn.hidden = false;
          primaryBtn.dataset.kind = current.primary.kind;
          primaryBtn.innerHTML = icon(current.primary.kind) + '<span>' + current.primary.label + '</span>';
        } else {
          primaryBtn.hidden = true;
          primaryBtn.dataset.kind = '';
          primaryBtn.innerHTML = '';
        }
      }
      if (secondaryWrap) {
        secondaryWrap.innerHTML = '';
        (current.secondary || []).forEach((action) => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'punch-secondary-btn';
          btn.dataset.kind = action.kind;
          btn.textContent = action.label;
          secondaryWrap.appendChild(btn);
        });
      }
      panel.hidden = false;
      if (idle) idle.hidden = true;
      onPanel(current);
    }

    function hide() {
      if (panel) panel.hidden = true;
      if (idle) idle.hidden = false;
      token = null;
    }

    function icon(kind) {
      const paths = {
        check_in: '<path d="M15 3h4a2 2 0 012 2v14a2 2 0 01-2 2h-4"/><path d="M10 17l5-5-5-5"/><path d="M15 12H3"/>',
        break_start: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
        break_end: '<circle cx="12" cy="12" r="9"/><path d="M8 12l3 3 5-6"/>',
        check_out: '<path d="M9 3H5a2 2 0 00-2 2v14a2 2 0 002 2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/>',
      };
      return '<svg viewBox="0 0 24 24" aria-hidden="true">' + (paths[kind] || paths.check_in) + '</svg>';
    }

    function setToken(value) { token = value || null; }

    async function punch(kind, confirm) {
      if (busy || !kind) return null;
      busy = true;
      setButtonsDisabled(true);
      try {
        const res = await postJSON('/api/punch', {
          token: token || undefined, kind: kind, confirm: !!confirm,
        });
        const data = (res && res.data) || {};
        if (data.confirm && data.guard) {
          pendingKind = kind;
          showGuard(data.guard);
          return data;
        }
        if (data.ok && data.receipt) {
          if (data.panel) paint(data.panel);
          showReceipt(data.receipt, data.undo_token);
          onMessage('');
          return data;
        }
        if (data.reason === 'expired') {
          hide();
          onMessage('That check took too long. Scan again.');
          return data;
        }
        if (data.panel) paint(data.panel);
        onMessage(data.message || 'That punch could not be recorded.');
        return data;
      } catch (err) {
        onMessage('Network error. Nothing was recorded.');
        return null;
      } finally {
        busy = false;
        setButtonsDisabled(false);
      }
    }

    function setButtonsDisabled(value) {
      [primaryBtn].forEach((el) => { if (el) el.disabled = value; });
      if (secondaryWrap) {
        Array.from(secondaryWrap.querySelectorAll('button')).forEach((el) => { el.disabled = value; });
      }
    }

    function showGuard(question) {
      if (!guard) return;
      if (guardInitials) guardInitials.textContent = (lastPanel && lastPanel.initials) || '!';
      if (guardTitle) guardTitle.textContent = question.title || '';
      if (guardSub && lastPanel) {
        guardSub.textContent = lastPanel.name + ' · ' + new Date().toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
      }
      if (guardBody) guardBody.textContent = question.body || '';
      if (guardChip) {
        guardChip.textContent = question.chip || '';
        guardChip.hidden = !question.chip;
      }
      if (guardCancel) guardCancel.textContent = question.cancel || 'Go back';
      if (guardConfirm) guardConfirm.textContent = question.confirm || 'Do it anyway';
      if (guardFoot) guardFoot.textContent = question.footnote || '';
      guard.hidden = false;
    }

    function closeGuard() {
      if (guard) guard.hidden = true;
      pendingKind = null;
    }

    function showReceipt(data, undoToken) {
      if (!receipt) return;
      if (receiptInitials) receiptInitials.textContent = data.initials || '';
      if (receiptTitle) receiptTitle.textContent = data.verb || 'Recorded';
      if (receiptSub) receiptSub.textContent = (data.name || '') + ' · ' + (data.date_label || '');
      if (receiptTime) receiptTime.textContent = data.time || '';
      if (receiptLine) receiptLine.textContent = data.line || '';
      undoLeft = typeof data.undo_seconds === 'number' ? data.undo_seconds : 60;
      receipt.dataset.token = undoToken || '';
      receipt.hidden = false;
      paintCountdown();
      clearInterval(undoTimer);
      undoTimer = setInterval(() => {
        undoLeft -= 1;
        if (undoLeft <= 0) {
          clearInterval(undoTimer);
          if (receiptUndo) { receiptUndo.disabled = true; }
          if (receiptCount) receiptCount.textContent = 'The undo window has closed. Use Fix on the punch instead.';
          return;
        }
        paintCountdown();
      }, 1000);
    }

    function paintCountdown() {
      if (receiptUndo) receiptUndo.disabled = undoLeft <= 0;
      if (receiptCount) {
        receiptCount.textContent = undoLeft > 0
          ? 'Undo stays open for ' + undoLeft + ' more second' + (undoLeft === 1 ? '' : 's')
          : 'The undo window has closed. Use Fix on the punch instead.';
      }
    }

    function closeReceipt() {
      clearInterval(undoTimer);
      if (receipt) receipt.hidden = true;
    }

    if (primaryBtn) {
      primaryBtn.addEventListener('click', () => punch(primaryBtn.dataset.kind, false));
    }
    if (secondaryWrap) {
      secondaryWrap.addEventListener('click', (event) => {
        const btn = event.target.closest('[data-kind]');
        if (btn) punch(btn.dataset.kind, false);
      });
    }
    if (guardCancel) {
      guardCancel.addEventListener('click', () => {
        closeGuard();
        onMessage('Nothing was recorded.');
      });
    }
    if (guardConfirm) {
      guardConfirm.addEventListener('click', () => {
        const kind = pendingKind;
        closeGuard();
        if (kind) punch(kind, true);
      });
    }
    if (receiptUndo) {
      receiptUndo.addEventListener('click', async () => {
        const undoToken = receipt ? receipt.dataset.token : '';
        receiptUndo.disabled = true;
        const res = await postJSON('/api/punch/undo', { token: undoToken });
        const data = (res && res.data) || {};
        closeReceipt();
        if (data.ok) {
          if (data.panel) paint(data.panel);
          onMessage(data.message || 'That punch was taken back.');
        } else {
          onMessage(data.message || 'That punch could not be taken back.');
        }
      });
    }
    if (receiptDone) {
      receiptDone.addEventListener('click', () => {
        closeReceipt();
        onMessage('');
      });
    }

    return { setToken, show: paint, hide, punch, closeGuard, closeReceipt };
  }

  return { create };
})();
