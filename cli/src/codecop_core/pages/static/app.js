// The console's one script: theme switch, tips for "?" and chart bars, copy buttons, closing open popovers.
// Each is a progressive extra: every page works without script.

const root = document.documentElement;
document.querySelector("[data-theme-toggle]")?.addEventListener("click", () => {
  const dark = root.getAttribute("data-theme") !== "dark";
  root.setAttribute("data-theme", dark ? "dark" : "light");
  try { localStorage.setItem("codecop-theme", dark ? "dark" : "light"); } catch (e) { /* storage blocked */ }
});

// Tips: any element with data-tip shows it on hover or focus, placed above the element.
let tip = null;
function showTip(node) {
  if (!tip) { tip = document.createElement("div"); tip.className = "tip"; tip.setAttribute("role", "tooltip"); document.body.append(tip); }
  tip.textContent = node.dataset.tip;
  tip.hidden = false;
  const box = node.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight;
  const left = Math.min(Math.max(8, box.left + box.width / 2 - w / 2), innerWidth - w - 8);
  const top = box.top - h - 8 < 8 ? box.bottom + 8 : box.top - h - 8;
  tip.style.left = left + "px";
  tip.style.top = top + "px";
}
function hideTip() { if (tip) tip.hidden = true; }
for (const kind of ["mouseover", "focusin"]) {
  document.addEventListener(kind, event => {
    const node = event.target.closest?.("[data-tip]");
    if (node) showTip(node); else hideTip();
  });
}
document.addEventListener("focusout", hideTip);
document.addEventListener("scroll", hideTip, true);

// Copy buttons.
document.addEventListener("click", event => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;
  navigator.clipboard?.writeText(button.dataset.copy).then(() => {
    button.classList.add("done");
    button.querySelector("span").textContent = "Copied";
    setTimeout(() => { button.classList.remove("done"); button.querySelector("span").textContent = "Copy"; }, 1500);
  });
});

// Popovers (details.pop-wrap): one open at a time, closed by a click outside or Escape.
document.addEventListener("click", event => {
  for (const open of document.querySelectorAll("details.pop-wrap[open]")) {
    if (!open.contains(event.target)) open.removeAttribute("open");
  }
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") for (const open of document.querySelectorAll("details.pop-wrap[open]")) open.removeAttribute("open");
});
