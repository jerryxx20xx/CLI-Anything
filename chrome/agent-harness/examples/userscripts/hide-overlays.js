// Auto-run user script: remove cookie banners and other fixed overlays that get
// in the way of clicks and screenshots.
//
//   cli-anything-chrome autorun add hide-overlays.js --match "https://*/*"
//
// Runs once per page load (default --run-at end, i.e. when the DOM is ready).
const SELECTORS = [
  '[id*="cookie" i][class*="banner" i]', '[class*="cookie-consent" i]', '[id*="consent" i]',
  '[class*="newsletter-popup" i]', '[aria-label*="cookie" i]',
];

const sweep = () => {
  for (const el of document.querySelectorAll(SELECTORS.join(','))) {
    const style = getComputedStyle(el);
    if (style.position === 'fixed' || style.position === 'sticky') el.remove();
  }
  // Pages often lock scrolling while an overlay is open.
  document.documentElement.style.overflow = 'auto';
  if (document.body) document.body.style.overflow = 'auto';
};

sweep();
// Banners are frequently inserted after load; keep sweeping for a few seconds.
const observer = new MutationObserver(sweep);
observer.observe(document.documentElement, { childList: true, subtree: true });
setTimeout(() => observer.disconnect(), 8000);
