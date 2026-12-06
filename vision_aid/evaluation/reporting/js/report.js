(function () {
  var printBtn = document.getElementById("print-report");
  if (printBtn) {
    printBtn.addEventListener("click", function () {
      window.print();
    });
  }

  var toggleBtn = document.getElementById("toggle-all-findings");
  function getDisclosures() {
    return Array.prototype.slice.call(
      document.querySelectorAll("details.finding-disclosure")
    );
  }

  function syncToggleLabel() {
    if (!toggleBtn) return;
    var items = getDisclosures();
    var allOpen =
      items.length > 0 &&
      items.every(function (el) {
        return el.open;
      });
    toggleBtn.textContent = allOpen ? "Collapse all" : "Expand all";
    toggleBtn.setAttribute("aria-pressed", allOpen ? "true" : "false");
  }

  if (toggleBtn) {
    toggleBtn.addEventListener("click", function () {
      var items = getDisclosures();
      var shouldOpen = !items.every(function (el) {
        return el.open;
      });
      items.forEach(function (el) {
        el.open = shouldOpen;
      });
      syncToggleLabel();
    });
    getDisclosures().forEach(function (el) {
      el.addEventListener("toggle", syncToggleLabel);
    });
    syncToggleLabel();
  }

  var openedForPrint = [];
  window.addEventListener("beforeprint", function () {
    openedForPrint = [];
    getDisclosures().forEach(function (el) {
      if (!el.open) {
        el.open = true;
        openedForPrint.push(el);
      }
    });
  });

  window.addEventListener("afterprint", function () {
    openedForPrint.forEach(function (el) {
      el.open = false;
    });
    openedForPrint = [];
    syncToggleLabel();
  });
})();
