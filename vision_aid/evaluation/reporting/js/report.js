(() => {
  const disclosures = () => [...document.querySelectorAll("details.finding-disclosure")];
  const toggleBtn = document.getElementById("toggle-all-findings");
  const syncToggle = () => {
    if (!toggleBtn) return;
    const items = disclosures();
    const allOpen = items.length > 0 && items.every((el) => el.open);
    toggleBtn.textContent = allOpen ? "Collapse all" : "Expand all";
    toggleBtn.setAttribute("aria-pressed", String(allOpen));
  };

  document.getElementById("print-report")?.addEventListener("click", () => window.print());
  if (toggleBtn) {
    toggleBtn.addEventListener("click", () => {
      const items = disclosures();
      const shouldOpen = !items.every((el) => el.open);
      items.forEach((el) => (el.open = shouldOpen));
      syncToggle();
    });
    disclosures().forEach((el) => el.addEventListener("toggle", syncToggle));
    syncToggle();
  }

  let openedForPrint = [];
  window.addEventListener("beforeprint", () => {
    openedForPrint = disclosures().filter((el) => !el.open);
    openedForPrint.forEach((el) => (el.open = true));
  });
  window.addEventListener("afterprint", () => {
    openedForPrint.forEach((el) => (el.open = false));
    openedForPrint = [];
    syncToggle();
  });
})();
