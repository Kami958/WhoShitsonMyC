"use strict";

function positionActionMenu(menu, right, top) {
  menu.style.left = Math.max(6, Math.min(right, innerWidth - 6) - menu.offsetWidth) + "px";
  menu.style.top = Math.max(6, Math.min(top, innerHeight - menu.offsetHeight - 6)) + "px";
}

window.wsmcRegisterShellInit(() => {
  for (const menu of document.querySelectorAll(".action-menu")) {
    const trigger = document.getElementById(menu.id + "Btn");
    if (trigger) {
      menu.addEventListener("beforetoggle", (e) => {
        if (e.newState !== "open") return;
        closeSummaryMenus();
        requestAnimationFrame(() => {
          const rect = trigger.getBoundingClientRect();
          positionActionMenu(menu, rect.right, rect.bottom + 4);
        });
      });
    }
    menu.addEventListener("click", (e) => {
      if (e.target.closest("button")) menu.hidePopover();
    }, true);
  }
  for (const pick of document.querySelectorAll(".pick")) {
    pick.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      pick.click();
    });
  }
  $("#treeToolsBtn").onclick = () => toggleToolPanel();

  document.addEventListener("keydown", (e) => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey || !state.compared ||
        $(".overlay:not(.hidden), dialog[open], :popover-open")) return;
    const key = e.key.toLowerCase();
    if (key !== "f" && key !== "l") return;
    e.preventDefault();
    if (key === "f") openTreeSearch();
    else openGotoPathDialog();
  });
  $("#treeSearchInput").addEventListener("keydown", (e) => {
    const path = e.target.value.trim();
    if (e.key !== "Enter" || !/^(?:[A-Za-z]:[\\/]|\\\\)/.test(path)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    collapseTreeSearch({ clear: true });
    openGotoPathDialog();
    $("#gotoPathInput").value = path;
    submitGotoPath();
  }, true);
});
