// Tokenade Browser Extension - Content Script
// Runs in the context of web pages

(function() {
  'use strict';

  // Chrome exposes the API on `chrome`, Firefox on `browser`.
  const runtime = (typeof browser !== 'undefined' && browser.runtime)
    ? browser.runtime
    : chrome.runtime;

  const targetOrigin = (window.location && window.location.origin && window.location.origin !== 'null')
    ? window.location.origin
    : '*';

  // Listen for messages from the extension
  window.addEventListener('message', (event) => {
    if (event.source !== window || !event.data || typeof event.data !== 'object') return;

    if (event.data.type === 'TOKENADE_GET_COOKIES') {
      runtime.sendMessage({
        type: 'getCookies',
        options: {},
      }).then(response => {
        window.postMessage({
          type: 'TOKENADE_COOKIES_RESULT',
          cookies: response ? response.cookies : [],
        }, targetOrigin);
      }).catch(() => {
        window.postMessage({
          type: 'TOKENADE_COOKIES_RESULT',
          cookies: [],
        }, targetOrigin);
      });
    }

    if (event.data.type === 'TOKENADE_GET_LOCALSTORAGE') {
      const out = {};
      try {
        for (let i = 0; i < localStorage.length; i++) {
          const k = localStorage.key(i);
          if (k != null) out[k] = localStorage.getItem(k);
        }
      } catch (_) { /* opaque origin */ }
      window.postMessage({
        type: 'TOKENADE_LOCALSTORAGE_RESULT',
        localStorage: out,
      }, targetOrigin);
    }

    if (event.data.type === 'TOKENADE_GET_SESSIONSTORAGE') {
      const out = {};
      try {
        for (let i = 0; i < sessionStorage.length; i++) {
          const k = sessionStorage.key(i);
          if (k != null) out[k] = sessionStorage.getItem(k);
        }
      } catch (_) { /* opaque origin */ }
      window.postMessage({
        type: 'TOKENADE_SESSIONSTORAGE_RESULT',
        sessionStorage: out,
      }, targetOrigin);
    }

    if (event.data.type === 'TOKENADE_SEND_SESSION') {
      runtime.sendMessage({
        type: 'SEND_TO_PROXY',
        session: event.data.session,
        proxyUrl: event.data.proxyUrl,
      }).then(response => {
        window.postMessage({
          type: 'TOKENADE_SEND_RESULT',
          success: !!(response && response.success),
          error: response ? response.error : 'no response from extension',
        }, targetOrigin);
      }).catch(err => {
        window.postMessage({
          type: 'TOKENADE_SEND_RESULT',
          success: false,
          error: String(err),
        }, targetOrigin);
      });
    }
  });
})();
