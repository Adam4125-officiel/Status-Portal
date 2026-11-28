// A read-only field marked data-select-on-click (the API keys on the Security, Channels
// and Display device pages) selects its whole value when clicked, ready to copy.
// It was an inline onclick="this.select()" until the CSP dropped 'unsafe-inline' for
// scripts; delegated from the document so it covers any page that has one.
(function () {
  document.addEventListener('click', function (e) {
    var field = e.target.closest && e.target.closest('[data-select-on-click]');
    if (field && typeof field.select === 'function') field.select();
  });
})();
