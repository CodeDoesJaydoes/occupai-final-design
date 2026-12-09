// Local account setup and sign-in. Credentials never enter browser storage.
'use strict';
const accessPage = document.body.dataset.page;
const accessElement = id => document.getElementById(id);
let setupRequired = false;
function workspaceDestination() {
  const requested = new URLSearchParams(window.location.search).get('next');
  return ['#analytics', '#activity', '#overview'].includes(requested) ? '/' + requested : '/';
}
function accessMessage(message, error = false) {
  const element = accessElement('accessMessage');
  element.textContent = message;
  element.hidden = !message;
  element.classList.toggle('error', error);
  element.setAttribute('role', error ? 'alert' : 'status');
}
function renderAccess(status) {
  setupRequired = !status.configured;
  document.title = setupRequired ? 'OccupAI · Create workspace account' : 'OccupAI · Sign in';
  accessElement('loginTitle').textContent = setupRequired ? 'Make it your workspace.' : 'Welcome back.';
  accessElement('loginDescription').textContent = setupRequired ? 'Create the local account for this laptop. Choose a username and a password to get started.' : 'Sign in to open your OccupAI workspace.';
  accessElement('accessSubmit').replaceChildren(document.createTextNode(setupRequired ? 'Create account' : 'Sign in'), Object.assign(document.createElement('span'), {textContent: '↗'}));
  accessElement('confirmPasswordField').hidden = !setupRequired;
  accessElement('confirmPassword').required = setupRequired;
  accessElement('loginPassword').minLength = setupRequired ? 12 : 1;
  accessElement('loginPassword').autocomplete = setupRequired ? 'new-password' : 'current-password';
  accessElement('passwordHelp').textContent = setupRequired ? 'Use 12–128 characters for your password. This account belongs to this workspace only.' : 'Use the account created on this laptop. A restart signs out existing sessions.';
  accessElement('accessForm').hidden = false;
  accessMessage(new URLSearchParams(window.location.search).has('expired') ? 'Your session ended. Sign in to continue.' : '');
}
async function loadAccess() {
  try {
    const response = await fetch('/api/auth/session', {signal: AbortSignal.timeout(8000)});
    const status = await response.json();
    if (!response.ok) throw Error(status.error || 'Workspace access is unavailable.');
    if (accessPage === 'about') {
      accessElement('workspaceLink').textContent = status.authenticated ? 'Open workspace ↗' : 'Sign in ↗';
      accessElement('workspaceLink').href = status.authenticated ? '/' : '/login';
      return;
    }
    if (status.authenticated) { window.location.replace(workspaceDestination()); return; }
    renderAccess(status);
  } catch (error) {
    if (accessPage === 'login') accessMessage(`${error.message} Reload this page to try again.`, true);
  }
}
if (accessPage === 'login') {
  accessElement('showPassword').addEventListener('click', () => {
    const visible = accessElement('loginPassword').type === 'password';
    for (const id of ['loginPassword', 'confirmPassword']) accessElement(id).type = visible ? 'text' : 'password';
    accessElement('showPassword').textContent = visible ? 'Hide' : 'Show';
    accessElement('showPassword').setAttribute('aria-pressed', String(visible));
    accessElement('showPassword').setAttribute('aria-label', visible ? 'Hide password' : 'Show password');
  });
  accessElement('accessForm').addEventListener('submit', async event => {
    event.preventDefault();
    if (!accessElement('accessForm').reportValidity()) return;
    if (setupRequired && accessElement('loginPassword').value !== accessElement('confirmPassword').value) {
      accessMessage('The passwords do not match. Please enter them again.', true); return;
    }
    const button = accessElement('accessSubmit');
    button.disabled = true;
    accessMessage(setupRequired ? 'Creating your local account…' : 'Signing in…');
    try {
      const response = await fetch(setupRequired ? '/api/auth/setup' : '/api/auth/login', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, signal: AbortSignal.timeout(15000),
        body: JSON.stringify({username: accessElement('loginUsername').value.trim(), password: accessElement('loginPassword').value, password_confirm: accessElement('confirmPassword').value})
      });
      const result = await response.json();
      accessElement('loginPassword').value = '';
      accessElement('confirmPassword').value = '';
      if (!response.ok) {
        if (response.status === 409) await loadAccess();
        throw Error(result.error || 'Could not sign in. Please try again.');
      }
      window.location.replace(workspaceDestination());
    } catch (error) {
      accessElement('loginPassword').value = '';
      accessElement('confirmPassword').value = '';
      accessMessage(error.message, true);
    } finally { button.disabled = false; }
  });
}
void loadAccess();
