// Keep native submitter semantics and focus while suppressing a repeated submission.
document.addEventListener('submit', event => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== 'post' || !form.checkValidity()) return;
  if (form.dataset.submitting) { event.preventDefault(); return; }
  form.dataset.submitting = 'true';
  form.setAttribute('aria-busy', 'true');
  for (const button of form.querySelectorAll('button:not([type]), button[type="submit"], input[type="submit"]')) {
    button.setAttribute('aria-disabled', 'true');
  }
  const status = document.getElementById('submission-status');
  if (status) status.textContent = 'Submitting your request. Please wait for the saved result.';
});
window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });

// A failed sign-in must have a discoverable focus target even after a full page load.
document.querySelector('[data-focus-on-load]')?.focus();

// Guided runs retain optional automatic refresh, but never force it on readers.
const runPage = document.querySelector('[data-auto-refresh="true"]');
const refreshToggle = runPage?.querySelector('[data-refresh-toggle]');
if (refreshToggle) {
  const checkbox = refreshToggle.querySelector('input');
  const preferenceKey = 'popify.guidedRefreshPath';
  refreshToggle.hidden = false;
  try { checkbox.checked = sessionStorage.getItem(preferenceKey) === location.pathname; } catch {}
  checkbox.addEventListener('change', () => {
    try {
      if (checkbox.checked) sessionStorage.setItem(preferenceKey, location.pathname);
      else sessionStorage.removeItem(preferenceKey);
    } catch {}
  });
  window.setInterval(() => {
    const active = document.activeElement;
    const interacting = active && active !== document.body && active !== document.documentElement;
    const submitting = document.querySelector('form[data-submitting="true"]');
    const selection = window.getSelection();
    if (checkbox.checked && !interacting && !submitting && (!selection || selection.isCollapsed)
        && document.visibilityState === 'visible') location.reload();
  }, 5000);
}

// Keep production scripts compatible with a strict same-origin Content Security Policy.
document.addEventListener('click', event => {
  if (event.target.closest('[data-refresh-page]')) location.reload();
});
