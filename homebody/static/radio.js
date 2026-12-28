/* Only the paired device gets playback identities. Never start, replay or retry a mutation. */
(() => {
  const $ = id => document.getElementById(id);
  const card = $('radio-card');
  const preset = $('radio-preset');
  const stations = [...document.querySelectorAll('.radio-stations [data-station]')];
  const known = id => stations.some(b => b.dataset.station === id);
  const modes = [...card.querySelectorAll('[data-dance]')];
  let current = null, saved = null, pending = null, allowed = false, writing = false;

  function reset() {
    allowed = false;
    pending?.abort();
    pending = current = saved = null;
    preset.hidden = true;
    writing = false;
    card.hidden = true;
  }
  function controls() {
    for (const button of stations) {
      button.disabled = !!writing || (!current && !saved) || current?.state === 'connecting';
      button.setAttribute('aria-pressed', String((current?.station_id ?? saved) === button.dataset.station));
    }
    for (const button of modes) {
      button.disabled = writing || !current || (!current.can_move && button.dataset.dance !== 'still');
      button.setAttribute('aria-pressed', String(current?.mode === button.dataset.dance));
    }
    $('radio-stop').disabled = writing === 'stop' || !current;
  }
  function show(body) {
    saved = known(body?.default_station) ? body.default_station : null;
    preset.hidden = body?.active !== false || !saved;
    if (!preset.hidden) $('radio-preset-note').textContent = 'Choose a station, then say “Turn on the radio”.';
    if (body?.active !== true || !known(body.station_id) || !/^[0-9a-f]{32}$/.test(body.session)
        || !modes.some(b => b.dataset.dance === body.mode) || typeof body.can_move !== 'boolean') {
      current = null; card.hidden = true; return;
    }
    if (!current) window.HomebodyVolume?.refresh();
    current = body;
    $('radio-state').textContent = body.state === 'connecting' ? 'Connecting…'
      : body.paused_for_voice ? 'Paused for voice'
      : body.state === 'playing' && body.player_enqueued ? 'Playing' : 'Buffering…';
    $('radio-note').textContent = body.can_move
      ? 'Buttons save your choices. Voice changes last until the radio stops.'
      : 'Station buttons save your choice. Dancing needs an awake robot and movement permission.';
    card.hidden = false;
  }
  async function request(action) {
    const selecting = known(action);
    if (!allowed || (!action && pending) || (action && !current && !(selecting && saved && !preset.hidden))) return;
    if (writing && (action !== 'stop' || writing === 'stop')) return;
    pending?.abort(); // A pending read must not overwrite a later choice.
    const controller = new AbortController();
    pending = controller;
    writing = action || false;
    controls();
    if (selecting) {
      if (current) $('radio-state').textContent = 'Tuning…';
      else $('radio-preset-note').textContent = 'Saving station…';
    }
    const timeout = setTimeout(() => controller.abort(), selecting ? 11000 : 6000);
    try {
      const response = await window.fetch('/api/audio/radio', {
        cache: 'no-store', signal: controller.signal,
        ...(action ? {method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify({session: current?.session, action})} : {}),
      });
      if (!response.ok) throw new Error('Unconfirmed radio state');
      const body = await response.json();
      if (pending === controller && allowed) show(body);
    } catch {
      if (pending !== controller) return;
      if (action) {
        $('radio-preset-note').textContent = 'Station not confirmed. Checking again…';
        $('radio-state').textContent = 'Change not confirmed';
        $('radio-note').textContent = 'Checking the radio again…';
        saved = null;
        if (!selecting) current = null;
      } else {
        current = saved = null; card.hidden = preset.hidden = true;
      }
    } finally {
      clearTimeout(timeout);
      if (pending === controller) { pending = null; writing = false; controls(); }
    }
  }
  function update(runtime, config) {
    if (window.HomebodyOwner?.isOwner() !== true || !runtime?.state || runtime.state === 'not_started'
        || runtime.kids_mode?.active || runtime.kids_mode?.locked || runtime.agent?.profile === 'agent'
        || config.capability_profile !== 'conversation' || !['awake', 'standby'].includes(runtime.power_mode)) {
      reset(); return;
    }
    allowed = true;
    if (!document.hidden && !$('panel-dashboard').hidden) request();
  }
  stations.forEach(b => b.addEventListener('click', () => request(b.dataset.station)));
  modes.forEach(b => b.addEventListener('click', () => request(b.dataset.dance)));
  $('radio-stop').addEventListener('click', () => request('stop'));
  window.HomebodyRadio = {update, reset};
})();
