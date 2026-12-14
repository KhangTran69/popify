// Preserve the clicked decision's name/value while preventing accidental double submission.
document.addEventListener('submit', event => {
  const form = event.target;
  if (form.method.toLowerCase() !== 'post' || !form.checkValidity()) return;
  if (form.dataset.submitting) { event.preventDefault(); return; }
  form.dataset.submitting = 'true';
  const button = event.submitter;
  if (button && button.name) {
    const value = document.createElement('input');
    value.type = 'hidden'; value.name = button.name; value.value = button.value;
    form.appendChild(value);
  }
  form.querySelectorAll('button').forEach(b => b.disabled = true);
  if (button) { button.textContent = 'Working…'; button.setAttribute('aria-busy', 'true'); }
});
window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });

// A failed sign-in must have a discoverable focus target even after a full page load.
document.querySelector('[data-focus-on-load]')?.focus();

// Timed reloads interrupt virtual-cursor reading even without DOM focus.
// Keep manual refresh as the default; remember opt-in only for this run.
const runPage = document.querySelector('[data-auto-refresh="true"]');
const refreshToggle = runPage?.querySelector('[data-refresh-toggle]');
if (refreshToggle) {
  const key = 'popify:auto-refresh:' + location.pathname;
  let enabled = false;
  try { enabled = sessionStorage.getItem(key) === 'true'; } catch { /* manual default */ }
  const update = () => {
    refreshToggle.setAttribute('aria-pressed', String(enabled));
    refreshToggle.querySelector('[data-refresh-state]').textContent = enabled ? 'On' : 'Off';
  };
  refreshToggle.hidden = false;
  update();
  refreshToggle.addEventListener('click', () => {
    enabled = !enabled;
    try { sessionStorage.setItem(key, String(enabled)); } catch { /* current page only */ }
    update();
  });
  window.setInterval(() => {
    if (!enabled) return;
    const active = document.activeElement;
    const editing = active && (['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON', 'A'].includes(active.tagName) || active.isContentEditable);
    const submitting = document.querySelector('form[data-submitting="true"]');
    const readingSelection = window.getSelection()?.isCollapsed === false;
    if (!editing && !submitting && !readingSelection && document.visibilityState === 'visible') location.reload();
  }, 5000);
}

// Keep production scripts compatible with a strict same-origin Content Security Policy.
document.addEventListener('click', event => {
  if (event.target.closest('[data-refresh-page]')) location.reload();
});
