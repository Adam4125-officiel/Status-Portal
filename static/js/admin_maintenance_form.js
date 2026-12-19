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

  // "Whole machine" buttons: tick every service mapped to that VM/host. A button
  // shows pressed while all of its services are ticked; clicking it then unticks
  // them. Recomputed on every change, so ticking by hand keeps the buttons honest.
  var deviceButtons = document.querySelectorAll('.device-pick');
  function boxesFor(btn) {
    var ids = (btn.getAttribute('data-service-ids') || '').split(',');
    var boxes = [];
    ids.forEach(function (id) {
      var box = document.querySelector('input[name="service_id"][value="' + id + '"]');
      if (box && !box.disabled) boxes.push(box);
    });
    return boxes;
  }
  function refreshDeviceButtons() {
    Array.prototype.forEach.call(deviceButtons, function (btn) {
      var boxes = boxesFor(btn);
      var all = boxes.length > 0 && boxes.every(function (b) { return b.checked; });
      btn.setAttribute('aria-pressed', all ? 'true' : 'false');
    });
  }
  Array.prototype.forEach.call(deviceButtons, function (btn) {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      var boxes = boxesFor(btn);
      var all = boxes.every(function (b) { return b.checked; });
      boxes.forEach(function (b) { b.checked = !all; });
      refreshDeviceButtons();
    });
  });
  document.querySelectorAll('input[name="service_id"]').forEach(function (box) {
    box.addEventListener('change', refreshDeviceButtons);
  });
  refreshDeviceButtons();
})();
