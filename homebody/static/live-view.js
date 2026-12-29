/* Live view: the owner's start/stop buttons and an honest sign that Reachy is watching. */
(() => {
  const $ = id => document.getElementById(id);
  const card = $('live-view-card'), start = $('everyday-live-view'), stop = $('live-view-stop');
  let allowed = false, sending = '', generation = 0, note = '';

  function clock(seconds) {
    const left = Math.max(0, Math.floor(seconds));
    return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
  }
  function reset() {
    generation += 1; allowed = false; sending = ''; note = '';
    card.hidden = start.hidden = true;
  }
  function update(runtime) {
    const view = runtime?.live_view;
    if (window.HomebodyOwner?.isOwner() !== true || !view || typeof view.active !== 'boolean'
        || runtime.kids_mode?.active || runtime.kids_mode?.locked) { reset(); return; }
    allowed = true;
    if (view.active || view.starting) note = '';
    // The banner stays for a failed request, so the reason is readable where the button was.
    card.hidden = !(view.active || view.starting || sending || note);
    start.hidden = Boolean(view.blocked_reason) || view.active || view.starting || Boolean(sending);
    card.dataset.active = String(view.active);
    $('live-view-title').textContent = view.active ? 'Reachy is watching live'
      : note ? 'Reachy is not watching' : 'Starting to look along…';
    $('live-view-note').textContent = view.active
      ? `Video goes to OpenAI until you stop. ${clock(view.seconds_remaining)} left.`
      : note || 'Nothing is sent until Reachy says it is looking.';
    stop.hidden = !(view.active || view.starting || sending);
    stop.disabled = sending === 'stop';
  }
  async function send(action) {
    if (!allowed || sending === action) return;
    const token = ++generation;
    sending = action; note = '';
    start.hidden = true; card.hidden = false; stop.disabled = action === 'stop';
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await window.fetch(`/api/live-view/${action}`, {method: 'POST', signal: controller.signal});
      const body = await response.json().catch(() => ({}));
      if (token !== generation) return;
      if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : '');
    } catch (error) {
      if (token !== generation) return;
      note = action === 'stop' ? 'Stop was not confirmed. Try again, or use Stop on Reachy.'
        : (error.name !== 'AbortError' && error.message) || 'Live view did not start.';
      $('live-view-note').textContent = note;
    } finally {
      clearTimeout(timer);
      if (token === generation) { sending = ''; stop.disabled = false; }
    }
  }
  function voices(options) {
    const select = $('live_voice');
    const custom = Array.isArray(options?.custom_voices) ? options.custom_voices : [];
    for (const voice of custom) {
      if (!/^voice_[A-Za-z0-9_-]{4,80}$/.test(voice?.id) || typeof voice.name !== 'string') continue;
      const existing = [...select.options].find(option => option.value === voice.id);
      if (existing) existing.textContent = `${voice.name} · designed for Reachy`;
      else select.add(new Option(`${voice.name} · designed for Reachy`, voice.id));
    }
    const budget = options?.budget;
    $('live-budget').textContent = budget && Number.isFinite(budget.estimated_usd)
      ? `About $${budget.estimated_usd.toFixed(2)} used this month${budget.limit_usd ? ` of your $${budget.limit_usd} limit` : ''}.` : '';
  }
  start.addEventListener('click', () => send('start'));
  stop.addEventListener('click', () => send('stop'));
  window.HomebodyLiveView = {update, reset, voices};
})();
