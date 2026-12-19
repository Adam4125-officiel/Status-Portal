(function () {
  function utcValue(offsetMinutes) {
    // datetime-local wants "YYYY-MM-DDTHH:MM" with no timezone - toISOString() is
    // always UTC, so slicing off the seconds/ms/Z gives exactly that, in UTC (which is
    // what the server compares against - see the field hint on this form).
    var d = new Date(Date.now() + (offsetMinutes || 0) * 60000);
    return d.toISOString().slice(0, 16);
  }

  var startsInput = document.getElementById('starts_at');
  var endsInput = document.getElementById('ends_at');
  if (!startsInput || !endsInput) return;

  if (!startsInput.value) startsInput.value = utcValue(0);
  if (!endsInput.value) endsInput.value = utcValue(60);

  var startsNowBtn = document.getElementById('starts_at_now');
  if (startsNowBtn) {
    startsNowBtn.addEventListener('click', function (e) {
      e.preventDefault();
      startsInput.value = utcValue(0);
    });
  }

  var endsNowBtn = document.getElementById('ends_at_now');
  if (endsNowBtn) {
    endsNowBtn.addEventListener('click', function (e) {
      e.preventDefault();
      endsInput.value = utcValue(60);
    });
  }

  // "+30m / +1h / +2h / +4h": ends_at = starts_at + that. An empty start means "now" (UTC,
  // like the Now button), and is filled in so the two fields stay consistent. The value
  // is "YYYY-MM-DDTHH:MM" in UTC, so it is parsed as UTC explicitly.
  Array.prototype.forEach.call(document.querySelectorAll('[data-duration-minutes]'), function (btn) {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      if (!startsInput.value) startsInput.value = utcValue(0);
      var start = new Date(startsInput.value + ':00Z');
      if (isNaN(start.getTime())) {
        start = new Date();
        startsInput.value = utcValue(0);
      }
      var minutes = parseInt(btn.getAttribute('data-duration-minutes'), 10);
      endsInput.value = new Date(start.getTime() + minutes * 60000).toISOString().slice(0, 16);
    });
  });
})();

// The machine fields are shared with the recurring-maintenance form, which has no start or
// end box, so they live in their own function: the one above returns early without those.
(function () {
  // "Include its VMs" only means something for the host, so it is hidden for any other
  // target (the server ignores it then too).
  var targetSelect = document.getElementById('target');
  var includeRow = document.getElementById('include_vms_row');
  var includeBox = document.getElementById('include_vms');
  function syncIncludeVms() {
    if (!targetSelect || !includeRow) return;
    includeRow.hidden = targetSelect.value !== 'host';
  }

  // Tags the services the chosen machine covers anyway with "(via machine)". They stay
  // clickable: ticking one is how you keep it covered if the machine is changed later.
  // Mirrors db._machine_match_sql(): a VM covers its own run_target, the host covers
  // 'host' and, with "Include its VMs", every 'vm:<name>'.
  function covers(target, runTarget) {
    if (!target || !runTarget) return false;
    if (target === 'host') {
      return runTarget === 'host' ||
        (!!includeBox && includeBox.checked && runTarget.indexOf('vm:') === 0 && runTarget.length > 3);
    }
    return runTarget === target;
  }
  function syncViaMachine() {
    var target = targetSelect ? targetSelect.value : '';
    Array.prototype.forEach.call(document.querySelectorAll('[data-run-target]'), function (label) {
      var tag = label.querySelector('.via-machine');
      var covered = covers(target, label.getAttribute('data-run-target'));
      if (covered && !tag) {
        tag = document.createElement('span');
        tag.className = 'via-machine';
        tag.textContent = '(via machine)';
        label.appendChild(tag);
      } else if (!covered && tag) {
        label.removeChild(tag);
      }
    });
  }
  function syncMachine() {
    syncIncludeVms();
    syncViaMachine();
  }
  if (targetSelect) targetSelect.addEventListener('change', syncMachine);
  if (includeBox) includeBox.addEventListener('change', syncViaMachine);
  syncMachine();
})();
