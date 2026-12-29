/* Only the paired device gets playback identities. Only a tap on Play starts sound; never replay or retry. */
(() => {
  const $ = id => document.getElementById(id);
  const card = $('radio-card');
  const preset = $('radio-preset');
  const stations = [...document.querySelectorAll('.radio-stations [data-station]')];
  const known = id => stations.some(b => b.dataset.station === id);
  const modes = [...card.querySelectorAll('[data-dance]')];
  let current = null, saved = null, pending = null, allowed = false, writing = false;

  const play = $('radio-play');
  let problem = ''; // Why the last tap on Play was refused, until the next tap.
  const output = $('radio-output');
  const options = $('radio-options');
  const localControls = [$('radio-local-volume'), $('radio-movement'), card.querySelector('.radio-modes')];
  const bluetooth = $('radio-bt-volume');
  const slider = $('radio-bt-range');
  const level = $('radio-bt-level');
  let gain = null;
  function showGain(body) {
    const valid = body?.speaker && /^[0-9a-f]{32}$/.test(body.output_id)
      && Number.isInteger(body.bluetooth_volume) && body.bluetooth_volume >= 0 && body.bluetooth_volume <= 100;
    const id = body?.output_id, session = body?.session || '';
    const changed = !valid || gain?.id !== id || gain?.session !== session || gain?.value !== body.bluetooth_volume;
    bluetooth.hidden = !valid;
    if (!changed) return; // A status poll must not move the thumb under a finger.
    gain = valid ? {id, session, value: body.bluetooth_volume} : null;
    if (valid) {
      const note = $(body.active ? 'radio-note' : 'radio-preset-note');
      if (bluetooth.parentElement !== note.parentElement) note.before(bluetooth);
    }
    slider.value = String(gain?.value ?? 0);
    level.textContent = gain ? `${gain.value}%` : '—';
  }
  function changeGain(value) {
    if (!gain || slider.disabled) return;
    value = Math.max(0, Math.min(100, value));
    if (value !== gain.value) request('volume', {output: gain.id, session: gain.session, volume: value});
  }
  slider.addEventListener('input', () => { level.textContent = `${slider.value}%`; });
  slider.addEventListener('change', () => changeGain(Number(slider.value)));
  $('radio-bt-down').addEventListener('click', () => { if (gain) changeGain(gain.value - 5); });
  $('radio-bt-up').addEventListener('click', () => { if (gain) changeGain(gain.value + 5); });
  function closeOptions() {
    options.hidden = true;
    output.setAttribute('aria-expanded', 'false');
    options.replaceChildren();
  }
  function forgetSpeaker() {
    showGain(null);
    closeOptions();
    output.textContent = 'Reachy';
    $('radio-speaker').textContent = '';
    $('radio-external').hidden = true;
    $('radio-preset-note').textContent = '';
  }
  function showOptions(body) {
    const buttons = [{id:'reachy', name:'Reachy'}, ...(Array.isArray(body?.speakers) ? body.speakers : [])];
    options.replaceChildren();
    for (const speaker of buttons) {
      if (!/^(reachy|[a-f0-9]{32})$/.test(speaker?.id) || typeof speaker.name !== 'string') continue;
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = speaker.name;
      button.addEventListener('click', () => request('output', speaker.id));
      options.append(button);
    }
    $('radio-preset-note').textContent = body.notice || 'Only radio goes to Bluetooth. Reachy keeps its own voice.';
    options.hidden = false;
    output.setAttribute('aria-expanded', 'true');
  }
  function reset() {
    problem = '';
    forgetSpeaker();
    allowed = false;
    pending?.abort();
    pending = current = saved = null;
    preset.hidden = true;
    writing = false;
    card.hidden = true;
  }
  function controls() {
    slider.disabled = !!writing || !gain;
    $('radio-bt-down').disabled = slider.disabled || gain.value === 0;
    $('radio-bt-up').disabled = slider.disabled || gain.value === 100;
    output.disabled = !!writing || !saved || !!current;
    for (const button of options.querySelectorAll('button')) button.disabled = output.disabled;
    for (const button of stations) {
      button.disabled = !!writing || (!current && !saved) || current?.state === 'connecting';
      button.setAttribute('aria-pressed', String((current?.station_id ?? saved) === button.dataset.station));
    }
    for (const button of modes) {
      button.disabled = writing || !current || (!current.can_move && button.dataset.dance !== 'still');
      button.setAttribute('aria-pressed', String(current?.mode === button.dataset.dance));
    }
    play.disabled = output.disabled;
    play.textContent = writing === 'play' ? 'Starting…' : 'Play radio';
    $('radio-stop').disabled = writing === 'stop' || !current;
  }
  function show(body) {
    saved = known(body?.default_station) ? body.default_station : null;
    preset.hidden = body?.active !== false || !saved;
    const external = typeof body?.speaker === 'string' && body.speaker.length > 0;
    showGain(body);
    const label = external ? body.speaker : 'Reachy';
    if (preset.hidden || output.textContent !== label) closeOptions();
    output.textContent = label;
    $('radio-speaker').textContent = external ? label : '';
    $('radio-external').hidden = !external;
    for (const element of localControls) element.hidden = external;
    if (!preset.hidden && options.hidden) $('radio-preset-note').textContent = problem || body.output_error || (external
      ? 'Reachy still speaks through its own speaker.' : '');
    if (body?.active !== true || !known(body.station_id) || !/^[0-9a-f]{32}$/.test(body.session)
        || !modes.some(b => b.dataset.dance === body.mode) || typeof body.can_move !== 'boolean') {
      current = null; card.hidden = true; return;
    }
    if (!current && !external) window.HomebodyVolume?.refresh();
    current = body;
    $('radio-state').textContent = body.state === 'connecting' ? 'Connecting…'
      : body.paused_for_voice ? 'Paused for voice'
      : body.state === 'playing' && body.player_enqueued ? 'Playing' : 'Buffering…';
    $('radio-note').textContent = external
      ? 'Radio volume leaves Reachy’s voice unchanged. Stop radio to switch speakers.'
      : body.can_move
      ? 'Buttons save your choices. Voice changes last until the radio stops.'
      : 'Station buttons save your choice. Dancing needs an awake robot and movement permission.';
    card.hidden = false;
  }
  async function request(action, speaker) {
    const choosing = action === 'outputs' || action === 'output';
    if (choosing && (current || preset.hidden)) return;
    const adjusting = action === 'volume';
    const starting = action === 'play';
    const selecting = choosing || adjusting || starting || known(action);
    if (!allowed || (!action && pending) || (action && !current && !(selecting && saved && !preset.hidden))) return;
    if (writing && (action !== 'stop' || writing === 'stop')) return;
    pending?.abort(); // A pending read must not overwrite a later choice.
    const controller = new AbortController();
    pending = controller;
    writing = action || false;
    if (action) problem = '';
    controls();
    if (selecting && !choosing) closeOptions();
    if (adjusting) {
      level.textContent = `${speaker.volume}%…`;
    } else if (choosing) {
      $('radio-preset-note').textContent = speaker ? 'Saving speaker…' : 'Checking paired speakers…';
    } else if (starting) {
      $('radio-preset-note').textContent = '';
    } else if (selecting) {
      if (current) $('radio-state').textContent = 'Tuning…';
      else $('radio-preset-note').textContent = 'Saving station…';
    }
    const timeout = setTimeout(() => controller.abort(), selecting ? 11000 : 6000);
    try {
      const url = '/api/audio/radio' + (choosing ? '/output' : adjusting ? '/volume' : '');
      const response = await window.fetch(url, {
        cache: 'no-store', signal: controller.signal,
        ...(action && action !== 'outputs' ? {method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify(adjusting ? speaker : choosing ? {output: speaker} : {session: current?.session, action})} : {}),
      });
      if (starting && response.status === 409) problem = String((await response.json())?.detail || '').slice(0, 160);
      if (!response.ok) throw new Error('Unconfirmed radio state');
      const body = await response.json();
      if (pending !== controller || !allowed) return;
      if (action === 'outputs') {
        showOptions(body);
      } else {
        if (choosing) closeOptions();
        show(body);
      }
    } catch {
      if (pending !== controller) return;
      if (adjusting) {
        showGain(null);
        $(current ? 'radio-note' : 'radio-preset-note').textContent = 'Volume not confirmed. Checking again…';
      } else if (starting) {
        $('radio-preset-note').textContent = problem ||= 'Radio not confirmed. Checking again…';
      } else if (action) {
        closeOptions();
        $('radio-preset-note').textContent = choosing ? 'Speaker not confirmed. Check again.'
          : 'Station not confirmed. Checking again…';
        $('radio-state').textContent = 'Change not confirmed';
        $('radio-note').textContent = 'Checking the radio again…';
        saved = null;
        if (!selecting) current = null;
      } else {
        forgetSpeaker();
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
  output.addEventListener('click', () => {
    if (options.hidden) return request('outputs');
    closeOptions();
    request();
  });
  stations.forEach(b => b.addEventListener('click', () => request(b.dataset.station)));
  modes.forEach(b => b.addEventListener('click', () => request(b.dataset.dance)));
  play.addEventListener('click', () => request('play'));
  $('radio-stop').addEventListener('click', () => request('stop'));
  window.HomebodyRadio = {update, reset};
})();
