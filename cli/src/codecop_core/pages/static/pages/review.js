// Review page: screenshot marks (one open at a time, without jumping the page), the full-size viewer centred on the
// open mark, proof files opened in place, the strip's links that highlight their rows, and the section bar showing
// where the reader is. Everything works without it: marks open with :target, files open in a new tab.
// Scroll the window (never an inner box) so a node sits under the top bar and the section bar.
// Where the bars end once the section bar is stuck under the top bar (not where it sits before the page scrolls).
function barsEnd() {
  return (document.querySelector(".top")?.offsetHeight || 0) + (document.querySelector(".secbar")?.offsetHeight || 0);
}
function bring(node, smooth, middle) {
  if (!node) return;
  const box = node.getBoundingClientRect();
  // middle: a single line (a row of a list) sits mid-screen, not under the bars, so it is seen among its neighbours.
  const offset = Math.max(barsEnd() + 12, middle ? (window.innerHeight - box.height) / 2 : 0);
  window.scrollTo({top: Math.max(0, box.top + window.scrollY - offset), behavior: smooth ? "smooth" : "auto"});
}
// Open every fold around a node, and a section's own fold when the node is a section.
function reveal(node) {
  for (let up = node; up; up = up.parentElement) if (up.tagName === "DETAILS") up.open = true;
  if (node && node.tagName === "SECTION") node.querySelector(":scope > details.fold")?.setAttribute("open", "");
}

function openMark(id, scroll) {
  for (const node of document.querySelectorAll(".mark.on, .markrow.on")) node.classList.remove("on");
  const row = document.getElementById(id);
  if (!row) return;
  reveal(row);
  row.classList.add("on");
  for (const mark of document.querySelectorAll(`.mark[data-mark="${CSS.escape(id)}"]`)) mark.classList.add("on");
  history.replaceState(history.state, "", "#" + id);
  if (scroll) bring(row.closest(".screen"), true);
  else row.scrollIntoView({block: "nearest"});
}

const viewer = document.getElementById("viewer");
function openViewer(screen) {
  const shot = screen.querySelector("[data-shot]");
  if (!viewer || !shot) return false;
  const body = viewer.querySelector(".viewer-body");
  body.replaceChildren(shot.cloneNode(true));
  const title = screen.querySelector("h3");
  const number = title?.querySelector(".sno")?.textContent || "";
  viewer.querySelector(".viewer-title").textContent = `Screenshot ${number}: ${title?.lastChild?.textContent.trim() || ""}`;
  viewer.showModal();
  const mark = body.querySelector(".mark.on");
  if (mark) requestAnimationFrame(() => {
    const box = body.getBoundingClientRect(), at = mark.getBoundingClientRect();
    body.scrollBy({left: at.left + at.width / 2 - box.left - box.width / 2, top: at.top + at.height / 2 - box.top - box.height / 2});
  });
  return true;
}

// A proof file the console stores opens here: an image as an image, anything else as text.
const proofBox = document.getElementById("proof");
async function openProof(link) {
  if (!proofBox) return false;
  const body = proofBox.querySelector(".viewer-body");
  proofBox.querySelector(".viewer-title").textContent = link.dataset.name || link.textContent.trim();
  proofBox.querySelector("[data-raw]").href = link.href;
  if (link.dataset.proof === "image") {
    const img = document.createElement("img");
    img.src = link.href;
    img.alt = link.dataset.name || "";
    body.replaceChildren(img);
  } else {
    const pre = document.createElement("pre");
    pre.textContent = "Loading…";
    body.replaceChildren(pre);
    fetch(link.href).then(r => r.ok ? r.text() : Promise.reject(r.status))
      .then(text => { pre.textContent = text.length > 400000 ? text.slice(0, 400000) + "\n… (cut here; open raw for the rest)" : text; })
      .catch(() => { pre.textContent = "This file could not be loaded. Open raw to try in a new tab."; });
  }
  proofBox.showModal();
  return true;
}

// The strip's links: open what folds them, scroll to the first, highlight them all.
function flash(ids) {
  const nodes = ids.map(id => document.getElementById(id)).filter(Boolean);
  for (const node of nodes) {
    reveal(node);
    node.classList.remove("flash");
    void node.offsetWidth;
    node.classList.add("flash");
  }
  bring(nodes[0], false, nodes[0]?.tagName === "LI");
  light(nodes[0]?.closest(".page section[id]")?.id);
  return nodes.length > 0;
}

document.addEventListener("click", event => {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  const proof = event.target.closest("[data-proof]");
  if (proof) {
    if (openProof(proof)) event.preventDefault();
    return;
  }
  const lit = event.target.closest("[data-flash]");
  if (lit && !lit.getAttribute("href").includes("?") && lit.dataset.flash.trim()) {
    if (flash(lit.dataset.flash.trim().split(/\s+/))) {
      event.preventDefault();
      history.replaceState(history.state, "", lit.hash);
    }
    return;
  }
  const zoom = event.target.closest("[data-zoom]") || (event.target.matches(".shot:not(.viewer .shot) img") ? event.target : null);
  if (zoom) {
    if (openViewer(zoom.closest(".screen"))) event.preventDefault();
    return;
  }
  if (event.target.closest("[data-close]") || event.target === viewer || event.target === proofBox) {
    event.target.closest("dialog")?.close();
    return;
  }
  const link = event.target.closest("[data-mark]");
  const jump = !link && event.target.closest('a[href^="#"]');
  if (jump && jump.hash.length > 1 && document.getElementById(jump.hash.slice(1))) {
    event.preventDefault();  // the window scrolls itself; a native jump could shift the page under the bars
    history.pushState(history.state, "", jump.hash);
    unfold();
    return;
  }
  if (!link) return;
  event.preventDefault();
  const id = link.dataset.mark;
  if (link.closest(".viewer")) viewer.close();
  if (document.getElementById(id)?.classList.contains("on") && link.closest(".markrow")) {
    document.getElementById(id).classList.remove("on");
    for (const mark of document.querySelectorAll(`.mark[data-mark="${CSS.escape(id)}"]`)) mark.classList.remove("on");
    return;
  }
  openMark(id, !link.closest(".screen"));
});
if (location.hash.startsWith("#mark-")) openMark(location.hash.slice(1), true);

// The section bar marks the section on screen: the one that spans the line just under the bar (none over a part
// with no tab); at the very bottom of the page, the last one in view.
const bar = [...document.querySelectorAll(".secbar a")];
const sections = bar.map(a => document.getElementById(a.hash.slice(1))).filter(Boolean)
  .sort((a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
function light(id) {
  for (const a of bar) a.classList.toggle("on", !!id && a.hash === "#" + id);
}
function follow() {
  // Under the section bar once it sticks; before that (the bar further down the page) the middle of the screen.
  const sb = document.querySelector(".secbar")?.getBoundingClientRect();
  const top = document.querySelector(".top")?.offsetHeight || 0;
  const line = sb ? (sb.top <= top + 1 ? sb.bottom + 24 : window.innerHeight / 2) : barsEnd() + 24;
  let current = sections.filter(s => { const r = s.getBoundingClientRect(); return r.top <= line && r.bottom > line; }).pop();
  if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2)
    current = sections.filter(s => s.getBoundingClientRect().top < window.innerHeight).pop() || current;
  light(current?.id);
}
if (sections.length) {
  let queued = false;
  window.addEventListener("scroll", () => {
    if (!queued) { queued = true; requestAnimationFrame(() => { queued = false; follow(); }); }
  }, {passive: true});
  follow();
}
// A folded section opens when a link leads into it (a point id in a finding, "Steps" in the section bar).
function unfold() {
  const target = location.hash && document.getElementById(location.hash.slice(1));
  if (!target) return;
  reveal(target);
  bring(target, false);
  light(target.closest(".page section[id]")?.id || target.id);
}
window.addEventListener("hashchange", unfold);
if (location.hash && !location.hash.startsWith("#mark-")) unfold();
