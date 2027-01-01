"use strict";

window.wsmcRegisterShellInit(() => {
  const tip = document.createElement("div");
  tip.id = "shellTooltip";
  tip.popover = "manual";
  tip.setAttribute("role", "tooltip");
  document.body.append(tip);

  let owner, timer, originalTitle;
  function close() {
    clearTimeout(timer);
    if (!owner) return;
    if (tip.matches(":popover-open")) tip.hidePopover();
    if (owner.getAttribute("aria-describedby") === tip.id) owner.removeAttribute("aria-describedby");
    if (originalTitle && owner.getAttribute("title") === "") owner.title = originalTitle;
    owner = null;
  }

  function show(target, keyboard) {
    const control = target.closest("[data-tip], [data-tip-key], [title]");
    if (control === owner) return;
    close();
    if (!control) return;
    // 共享组件仍写 title，交互期间临时抑制系统气泡，保留设置搜索的索引来源。
    originalTitle = control.getAttribute("title");
    const key = control.dataset.tipKey;
    const text = key ? t(key) : control.dataset.tip || originalTitle;
    if (!text) return;
    owner = control;
    if (originalTitle) control.title = "";
    timer = setTimeout(() => {
      if (!control.isConnected || !control.getClientRects().length) return close();
      tip.textContent = text;
      if (!control.hasAttribute("aria-describedby")) control.setAttribute("aria-describedby", tip.id);
      tip.showPopover();
      const rect = control.getBoundingClientRect();
      const gap = 8;
      const width = tip.offsetWidth, height = tip.offsetHeight;
      const beside = control.matches(".snap") && rect.right + width + 2 * gap <= innerWidth;
      const x = beside ? rect.right + gap : rect.left + (rect.width - width) / 2;
      const y = beside ? rect.top : rect.bottom + gap + height <= innerHeight - gap
        ? rect.bottom + gap : rect.top - height - gap;
      tip.style.left = Math.max(gap, Math.min(x, innerWidth - width - gap)) + "px";
      tip.style.top = Math.max(gap, Math.min(y, innerHeight - height - gap)) + "px";
    }, keyboard ? 0 : 420);
  }

  document.addEventListener("pointerover", e => {
    if (e.pointerType !== "touch" && !e.buttons) show(e.target, false);
  });
  document.addEventListener("pointerout", e => {
    if (owner && !owner.contains(e.relatedTarget)) close();
  });
  document.addEventListener("focusin", e => {
    if (e.target.matches(":focus-visible")) show(e.target, true);
  });
  document.addEventListener("focusout", close);
  document.addEventListener("keydown", close, true);
  document.addEventListener("pointerdown", close, true);
  document.addEventListener("scroll", close, true);
  window.addEventListener("blur", close);
  window.addEventListener("resize", close);
});
