// Applied before CSS paints, to avoid a flash of the wrong theme on load. Loaded as a
// blocking script in <head> (base.html) for that reason - it was inline until the CSP
// dropped 'unsafe-inline' for scripts.
// Mirrors theme.js's own fallback: no saved choice yet -> follow the OS preference.
(function () {
  // Precedence, matching theme.js exactly: this browser's own saved choice wins
  // (it's the most recent deliberate action taken here), then the signed-in
  // user's account preference (so a new device looks right immediately), then
  // the OS setting.
  var saved = localStorage.getItem('portal-theme');
  var server = document.documentElement.getAttribute('data-server-theme');
  var choice = saved || server;
  var wantsLight = choice ? choice === 'light'
    : (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches);
  if (wantsLight) {
    document.documentElement.setAttribute('data-theme', 'light');
  } else {
    document.documentElement.removeAttribute('data-theme');
  }
})();
