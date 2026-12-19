// SPDX-License-Identifier: AGPL-3.0-or-later
// Passkeys (WebAuthn) in the browser. The server makes the options and checks the answer
// (app/passkeys.py); this file only converts between JSON and the browser's binary API.
//   form[data-passkey-register]  add a passkey (Security page), with an optional name input
//   [data-passkey-login]          log in with a passkey (login page, or the second step)
(() => {
  'use strict';
  const supported = !!(window.PublicKeyCredential && navigator.credentials);

  const toBytes = (s) => {
    const b64 = s.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((s.length + 3) % 4);
    return Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  };
  const toText = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf)))
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

  const post = async (url, body) => {
    const r = await fetch(url, {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {}),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || r.statusText);
    return data;
  };

  const credentialJSON = (cred) => {
    const r = cred.response;
    const response = {clientDataJSON: toText(r.clientDataJSON)};
    if (r.attestationObject) {
      response.attestationObject = toText(r.attestationObject);
      if (r.getTransports) response.transports = r.getTransports();
    } else {
      response.authenticatorData = toText(r.authenticatorData);
      response.signature = toText(r.signature);
      if (r.userHandle) response.userHandle = toText(r.userHandle);
    }
    return {id: cred.id, rawId: toText(cred.rawId), type: cred.type, response,
            clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {}};
  };

  const fail = (el, err) => {
    if (err && err.name === 'NotAllowedError') return;  // cancelled, or timed out
    window.alert(`${el.dataset.error || 'Passkey failed'}\n${err ? err.message : ''}`);
  };

  async function register(form) {
    const o = await post('/account/passkeys/options');
    o.challenge = toBytes(o.challenge);
    o.user.id = toBytes(o.user.id);
    (o.excludeCredentials || []).forEach((c) => { c.id = toBytes(c.id); });
    const cred = await navigator.credentials.create({publicKey: o});
    const name = (form.querySelector('[name=name]') || {}).value || '';
    await post('/account/passkeys', {credential: credentialJSON(cred), name});
    // A small form post, so the page reloads with the new list (and recovery codes, the first time).
    const f = document.createElement('form');
    f.method = 'post'; f.action = '/account/passkeys/added';
    document.body.append(f); f.submit();
  }

  async function login() {
    const o = await post('/auth/passkey/options');
    o.challenge = toBytes(o.challenge);
    (o.allowCredentials || []).forEach((c) => { c.id = toBytes(c.id); });
    const cred = await navigator.credentials.get({publicKey: o});
    const r = await post('/auth/passkey', {credential: credentialJSON(cred)});
    window.location.href = r.next || '/';
  }

  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-passkey-login]').forEach((b) => { b.hidden = !supported; });
    document.querySelectorAll('[data-passkey-unsupported]').forEach((p) => { p.hidden = supported; });
    document.querySelectorAll('form[data-passkey-register] button').forEach((b) => { b.disabled = !supported; });
  });

  document.addEventListener('submit', (e) => {
    const form = e.target.closest('form[data-passkey-register]');
    if (!form) return;
    e.preventDefault();
    register(form).catch((err) => fail(form, err));
  });

  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-passkey-login]');
    if (b) login().catch((err) => fail(b, err));
  });
})();
