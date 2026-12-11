// Auto-run user script: remember every uncaught error and failed request of a
// page so an automation run can check them afterwards.
//
//   cli-anything-chrome autorun add record-errors.js --run-at start
//   ... browse / run a script ...
//   cli-anything-chrome js eval "window.__pageErrors"
//
// --run-at start matters: the hooks must be in place before the page's own
// scripts run.
window.__pageErrors = [];
const remember = (kind, detail) => {
  if (window.__pageErrors.length < 200) {
    window.__pageErrors.push({ kind, detail: String(detail).slice(0, 500), at: Date.now() });
  }
};

window.addEventListener('error', (event) => {
  if (event.target && event.target !== window && (event.target.src || event.target.href)) {
    remember('resource', event.target.src || event.target.href);
  } else {
    remember('error', event.message);
  }
}, true);
window.addEventListener('unhandledrejection', (event) => remember('rejection', event.reason));

const originalFetch = window.fetch;
window.fetch = async function (...args) {
  try {
    const response = await originalFetch.apply(this, args);
    if (!response.ok) remember('http', response.status + ' ' + response.url);
    return response;
  } catch (error) {
    remember('network', (args[0] && args[0].url) || args[0]);
    throw error;
  }
};
