(function () {
  function checkConnection() {
    if (navigator.onLine) {
      window.location.reload();
    } else {
      var retryBtn = document.getElementById("retry-btn");
      if (!retryBtn) return;
      var orig = retryBtn.textContent;
      retryBtn.textContent = "Still offline...";
      setTimeout(function () {
        retryBtn.textContent = orig;
      }, 1500);
    }
  }

  var retryBtn = document.getElementById("retry-btn");
  if (retryBtn) {
    retryBtn.addEventListener("click", checkConnection);
  }

  window.addEventListener("online", function () {
    var badge = document.querySelector(".status-badge span:last-child");
    if (badge) badge.textContent = "Reconnecting...";
    setTimeout(function () {
      window.location.reload();
    }, 500);
  });
})();
