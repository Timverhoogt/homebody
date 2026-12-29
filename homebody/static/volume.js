/* Speaker-only controls: releasing the slider sets the level; a draft is never shown as confirmed; stale replies cannot survive owner/Kids/offline changes. */
(() => {
  const $ = id => document.getElementById(id);
  let confirmed = null, dirty = false, blocked = true, ownerAllowed = false;
  let reading = false, writing = false, generation = 0, uncertain = false, queued = null;
  const requests = new Set();
  function valid(body) {
    return body && Number.isInteger(body.volume) && body.volume >= 0 && body.volume <= 100
      && typeof body.muted === 'boolean' && body.muted === (body.volume === 0) && typeof body.can_unmute === 'boolean';
  }
  function controls() {
    const unavailable = blocked || !ownerAllowed || !confirmed || uncertain || writing;
    // Stays usable while a change is on its way, so arrow keys keep focus; the last value wins.
    $('speaker-volume').disabled = blocked || !ownerAllowed || !confirmed || uncertain;
    $('radio-level').textContent = confirmed && !uncertain ? `${confirmed.volume}%` : '—';
    $('radio-down').disabled = unavailable || reading || confirmed.volume === 0;
    $('radio-up').disabled = unavailable || reading || confirmed.volume === 100;
    $('speaker-mute').disabled = unavailable || reading || (confirmed?.muted && !confirmed.can_unmute);
    $('speaker-refresh').disabled = blocked || !ownerAllowed || reading || writing;
    $('speaker-refresh').hidden = Boolean(confirmed) && !uncertain;
    // The slider already shows a confirmed level; spell it out only when that is not the whole story.
    $('speaker-confirmed').classList.toggle('sr-only', Boolean(confirmed) && !confirmed.muted && !uncertain);
    $('speaker-mute').textContent = confirmed?.muted ? 'Unmute' : 'Mute';
  }
  function render(body) {
    if (!valid(body)) throw new Error('No verified speaker state returned');
    confirmed = body; uncertain = false;
    $('speaker-confirmed').textContent = body.muted ? 'Muted · 0%' : `Speaker · ${body.volume}%`;
    if (!dirty && !queued) {
      $('speaker-volume').value = String(body.volume);
      $('speaker-draft').textContent = `${body.volume}%`;
    }
    controls();
  }
  function reset(message) {
    generation += 1;
    requests.forEach(controller => controller.abort()); requests.clear();
    confirmed = null; dirty = false; queued = null; reading = false; writing = false; blocked = true;
    $('speaker-confirmed').textContent = 'Speaker · unknown';
    $('speaker-draft').textContent = '—';
    $('speaker-message').textContent = message;
    controls();
  }
  async function api(payload) {
    const controller = new AbortController(); requests.add(controller);
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await window.fetch('/api/audio/volume', {
        cache:'no-store', signal:controller.signal,
        ...(payload === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)}),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
      if (!valid(body)) throw new Error('No verified speaker state returned');
      return body;
    } finally { clearTimeout(timer); requests.delete(controller); }
  }
  async function refresh() {
    if (reading || writing || blocked || !ownerAllowed || document.hidden) return;
    const token = generation;
    reading = true; controls();
    try {
      const body = await api();
      if (token !== generation || blocked || !ownerAllowed) return;
      render(body);
    } catch (error) {
      if (token !== generation) return;
      confirmed = null;
      $('speaker-confirmed').textContent = 'Speaker · unknown';
      $('speaker-message').textContent = `Speaker volume unavailable: ${error.message}`;
    } finally {
      if (token === generation) { reading = false; controls(); }
    }
  }
  async function change(payload) {
    if (blocked || !ownerAllowed || !confirmed || uncertain) return;
    if (writing) { queued = payload; return; }
    const token = ++generation; // also retires a read that is still on its way
    reading = false; writing = true; dirty = false; controls();
    $('speaker-message').textContent = 'Changing speaker level…';
    try {
      const body = await api(payload);
      if (token !== generation || blocked || !ownerAllowed) return;
      render(body);
      $('speaker-message').textContent = body.muted ? 'Speaker muted. Microphone unchanged.' : `Speaker set and verified at ${body.volume}%.`;
    } catch (error) {
      if (token !== generation) return;
      uncertain = true; queued = null; dirty = false;
      $('speaker-confirmed').textContent = `Last verified · ${confirmed.volume}% · read again`;
      $('speaker-message').textContent = `Speaker change not confirmed: ${error.message}. Read current volume before retrying.`;
    } finally {
      if (token === generation) {
        writing = false; controls();
        const next = queued; queued = null;
        if (next) change(next);
      }
    }
  }
  function update(runtime) {
    ownerAllowed = window.HomebodyOwner?.isOwner() === true;
    const kids = runtime?.kids_mode || {};
    if (!ownerAllowed || !runtime?.state || runtime.state === 'not_started' || kids.active || kids.locked) {
      reset(kids.active || kids.locked ? 'Speaker controls are locked during Kids Mode.' : 'Pair an owner device and wait for Reachy to be ready.');
      return;
    }
    const wasBlocked = blocked;
    blocked = false; controls();
    if (wasBlocked) refresh();
  }
  function owner(allowed) {
    ownerAllowed = allowed === true;
    if (!ownerAllowed) reset('Owner session ended. Speaker controls locked.');
  }
  $('speaker-volume').addEventListener('input', () => {
    dirty = true;
    $('speaker-draft').textContent = `${$('speaker-volume').value}%`;
  });
  $('speaker-volume').addEventListener('change', () => change({volume:Number($('speaker-volume').value)}));
  // Dragged and put back: no change event follows, so stop treating it as an edit.
  $('speaker-volume').addEventListener('pointerup', () => setTimeout(() => {
    if (!writing && Number($('speaker-volume').value) === confirmed?.volume) dirty = false;
  }));
  $('speaker-mute').addEventListener('click', () => { if (confirmed) change({muted:!confirmed.muted}); });
  $('speaker-refresh').addEventListener('click', refresh);
  for (const [id, step] of [['radio-down', -5], ['radio-up', 5]]) {
    $(id).addEventListener('click', () => {
      if (!confirmed || uncertain || $('radio-card').hidden || $('radio-local-volume').hidden) return;
      change({volume: Math.max(0, Math.min(100, confirmed.volume + step))});
    });
  }
  window.HomebodyVolume = {refresh, update, owner, offline:() => reset('Reachy is unreachable. Speaker volume unknown.')};
  controls();
  setInterval(() => { if (!$('panel-settings').hidden || (!$('radio-card').hidden && !$('radio-local-volume').hidden)) refresh(); }, 10000);
})();
