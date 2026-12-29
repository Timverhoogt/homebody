/* Settings navigation: one visible category or sub-page at a time. [data-settings-open] rows lead to a
   sub-page, whose Back returns to its category. This controller only toggles [hidden] and moves focus. It never saves,
   grants, connects, starts media or moves the robot, and it never writes to a form field. */
(() => {
  const panel = document.getElementById('panel-settings');
  if (!panel) return;
  const categories = [...panel.querySelectorAll('[data-settings-category]')];
  const buttons = [...panel.querySelectorAll('[data-settings-nav]')];
  const shell = panel.querySelector('.settings-shell');
  const SUMMARIES = Object.fromEntries([...panel.querySelectorAll('[data-settings-summary]')].map(el => [el.dataset.settingsSummary, el]));
  const saveBar = document.getElementById('settings-save');
  const formMessage = document.getElementById('form-message');
  const STORAGE_KEY = 'homebody-settings-category';
  const DEFAULT_CATEGORY = 'everyday';
  let current = '';

  const byKey = key => categories.find(category => category.dataset.settingsCategory === key);

  /** Show one category. ``userInitiated`` scrolls to the top like a page change; restores do not. */
  function select(key, { userInitiated = false, back = false } = {}) {
    const category = byKey(key) || byKey(DEFAULT_CATEGORY) || categories[0];
    if (!category) return null;
    key = category.dataset.settingsCategory;
    const top = category.dataset.settingsParent || key;
    categories.forEach(candidate => { candidate.hidden = candidate !== category; });
    buttons.forEach(button => {
      const active = button.dataset.settingsNav === top;
      button.classList.toggle('active', active);
      if (active) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
    shell.dataset.view = 'detail'; // small windows show one pane: this page instead of the list
    // Preferences save on change; Save connection is offered only beside connection details.
    const manual = Boolean(category.querySelector('[data-manual]'));
    if (saveBar) {
      saveBar.hidden = !manual;
      const rows = category.querySelector('.settings-rows');
      if (manual && rows) rows.before(saveBar);
      else if (manual) category.append(saveBar);
    }
    current = key;
    try { window.localStorage.setItem(STORAGE_KEY, top); } catch (_) { /* private mode */ }
    panel.dispatchEvent(new CustomEvent('homebody-settings-page', { detail: key }));
    if (userInitiated) {
      const hash = `#settings/${key}`;
      if (window.location.hash !== hash) window.history[back ? 'replaceState' : 'pushState'](null, '', hash);
      window.scrollTo({ top: 0, behavior: 'instant' });
      if (getComputedStyle(category.querySelector('.settings-back')).display !== 'none') {
        const title = category.querySelector('.settings-category-title');
        title.tabIndex = -1;
        title.focus({ preventScroll: true });
      }
    }
    return category;
  }

  /** The list of categories. Wide windows keep a category open beside it. */
  function root({ focus = false } = {}) {
    const top = byKey(current)?.dataset.settingsParent || current;
    if (top !== current) select(top);
    shell.dataset.view = 'index';
    if (focus) {
      if (window.location.hash !== '#settings') window.history.replaceState(null, '', '#settings');
      window.scrollTo({ top: 0, behavior: 'instant' });
      buttons.find(button => button.dataset.settingsNav === top)?.focus({ preventScroll: true });
    }
  }

  /** Follow the address: #settings is the list, #settings/voice a page (reload, Android and browser Back). */
  function restore() {
    const [tab, key] = window.location.hash.slice(1).split('/');
    if (tab !== 'settings') return;
    if (key && byKey(key)) select(key);
    else root();
  }

  /** Show what is set now under each category, instead of describing the category. */
  function describe(values) {
    Object.entries(values).forEach(([key, value]) => {
      if (value && SUMMARIES[key] && SUMMARIES[key].textContent !== value) SUMMARIES[key].textContent = value;
    });
  }

  /** Select the category containing ``target`` (element or id), open every ancestor disclosure and
      bring the control into view. Returns the element, or null when it is not inside Settings. */
  const sideBySide = () => getComputedStyle(panel.querySelector('[data-settings-root]')).display === 'none';

  function reveal(target, { focus = true } = {}) {
    const element = typeof target === 'string' ? document.getElementById(target) : target;
    if (!element || !panel.contains(element)) return null;
    const category = element.closest('[data-settings-category]');
    if (category) {
      const key = category.dataset.settingsCategory;
      select(key);
      // The address follows, so a reload or Back lands on this page rather than on the list.
      if (window.location.hash.startsWith('#settings')) window.history.replaceState(null, '', `#settings/${key}`);
    }
    for (let parent = element.parentElement; parent && parent !== panel; parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
    const still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    element.scrollIntoView({ block: 'center', behavior: still ? 'auto' : 'smooth' });
    if (focus) {
      const focusable = element.matches('input, select, textarea, button, a[href], [tabindex]')
        ? element
        : element.querySelector('input:not([type="hidden"]), select, textarea, button, [tabindex]') || element;
      focusable.focus({ preventScroll: true });
    }
    return element;
  }

  buttons.forEach((button, index) => {
    button.addEventListener('click', () => select(button.dataset.settingsNav, { userInitiated: true }));
    button.addEventListener('keydown', event => {
      if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      let next = index;
      if (event.key === 'ArrowUp') next = (index - 1 + buttons.length) % buttons.length;
      if (event.key === 'ArrowDown') next = (index + 1) % buttons.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = buttons.length - 1;
      buttons[next].focus();
      // Beside the page, arrows also open it; in the one-pane list they only move, Enter opens.
      if (sideBySide()) select(buttons[next].dataset.settingsNav, { userInitiated: true });
    });
  });
  panel.querySelectorAll('[data-settings-open]').forEach(button => button.addEventListener('click', () => {
    select(button.dataset.settingsOpen, { userInitiated: true, back: button.classList.contains('settings-back') });
  }));
  panel.querySelectorAll('[data-settings-root]').forEach(button => button.addEventListener('click', () => root({ focus: true })));

  /** Hide a category this host cannot use; an owner already on it returns to the first one. */
  function offer(key, available) {
    buttons.filter(button => button.dataset.settingsNav === key).forEach(button => { button.closest('li').hidden = !available; });
    if (!available && current === key) {
      const view = shell.dataset.view;
      select(DEFAULT_CATEGORY);
      shell.dataset.view = view;
    }
  }

  // Browser validation cannot focus a control in a hidden category; reveal it first so the native
  // message lands on the field. Fields associated through form="settings-form" live outside the
  // <form>, so listen on the panel (invalid does not bubble).
  let invalidBatch = false;
  panel.addEventListener('invalid', event => {
    const field = event.target;
    if (!(field instanceof Element) || field.form?.id !== 'settings-form') return;
    // One submit fires invalid for every bad field; only the first one chooses the category, so the
    // field the browser then focuses is the one that was revealed.
    if (invalidBatch) return;
    invalidBatch = true;
    queueMicrotask(() => { invalidBatch = false; });
    if (!field.closest('[data-settings-category]')?.hidden && !field.closest('details:not([open])')) return;
    reveal(field, { focus: false });
    if (formMessage) {
      formMessage.textContent = 'Not saved: check the highlighted field.';
      formMessage.className = 'message error';
    }
  }, true);

  let restored = DEFAULT_CATEGORY;
  try { restored = window.localStorage.getItem(STORAGE_KEY) || DEFAULT_CATEGORY; } catch (_) { /* private mode */ }
  select(restored);
  root();
  restore();

  window.HomebodySettings = { reveal, select, root, restore, describe, offer, current: () => current };
})();
