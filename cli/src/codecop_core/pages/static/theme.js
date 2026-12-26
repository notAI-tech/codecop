// Applied before the page paints, so there is no flash of the other theme.
// Light is the default; dark only when the reader chose it with the toggle.
(function () {
  var stored = null;
  try { stored = localStorage.getItem("codecop-theme"); } catch (e) { /* storage blocked */ }
  document.documentElement.setAttribute("data-theme", stored === "dark" ? "dark" : "light");
})();
