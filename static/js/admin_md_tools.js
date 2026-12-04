(function () {
  // The "Preview: Page / Email / Discord" buttons under every Markdown message box
  // (templates/_md_tools.html). Posts the box's current text to /admin/preview, which
  // renders it with the same code the real send uses, and shows the answer in a panel
  // under the box. The panel carries data-holds-refresh, so an auto-refreshing page
  // doesn't reload while it's open. An email preview goes into a sandboxed iframe
  // (srcdoc): it is a whole HTML document with its own styles, and sandboxing keeps it
  // from running anything or navigating the admin page.
  var meta = document.querySelector('meta[name="csrf-token"]');
  var token = meta ? meta.content : '';
  var LABELS = { page: 'On the page', email: 'As an email', discord: 'On Discord' };

  function valueOf(selector) {
    if (!selector) return '';
    var el = document.querySelector(selector);
    return el ? el.value : '';
  }

  function show(tools, title, note) {
    var panel = tools.querySelector('.md-tools__panel');
    panel.hidden = false;
    tools.querySelector('.md-tools__panel-title').textContent = title;
    var noteEl = tools.querySelector('.md-tools__note');
    noteEl.textContent = note || '';
    noteEl.hidden = !note;
    return tools.querySelector('.md-tools__out');
  }

  function preview(tools, target) {
    var textarea = document.getElementById(tools.getAttribute('data-md-target'));
    if (!textarea) return;
    var body = new FormData();
    body.append('csrf_token', token);
    body.append('context', tools.getAttribute('data-md-context'));
    body.append('target', target);
    body.append('text', textarea.value);
    body.append('title', tools.getAttribute('data-md-title') || valueOf(tools.getAttribute('data-md-title-from')));
    body.append('tone', valueOf(tools.getAttribute('data-md-tone-from')));
    body.append('status', valueOf(tools.getAttribute('data-md-status-from')));
    var out = show(tools, LABELS[target] + ' — loading…', '');
    fetch(tools.getAttribute('data-md-url'), { method: 'POST', body: body, credentials: 'same-origin' })
      .then(function (response) {
        return response.json().then(function (data) { return { ok: response.ok, data: data }; });
      })
      .then(function (result) {
        var data = result.data || {};
        if (!result.ok || data.error) {
          show(tools, LABELS[target], data.error || 'The preview could not be made.');
          out.textContent = '';
          return;
        }
        show(tools, LABELS[target], data.note || '');
        out.textContent = '';
        if (data.email) {
          var frame = document.createElement('iframe');
          frame.className = 'md-tools__email';
          frame.setAttribute('sandbox', '');
          frame.setAttribute('title', 'Email preview');
          frame.srcdoc = data.email;
          out.appendChild(frame);
        } else {
          // Server-rendered by markdown_render (raw HTML escaped there), not user HTML.
          out.innerHTML = data.html || '';
        }
      })
      .catch(function () {
        show(tools, LABELS[target], 'The preview could not be made (is the portal still running?).');
      });
  }

  document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-md-preview], [data-md-close]');
    if (!button) return;
    var tools = button.closest('.md-tools');
    if (!tools) return;
    event.preventDefault();
    if (button.hasAttribute('data-md-close')) {
      tools.querySelector('.md-tools__panel').hidden = true;
      return;
    }
    preview(tools, button.getAttribute('data-md-preview'));
  });
})();
