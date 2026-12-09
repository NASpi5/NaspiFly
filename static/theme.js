// Loaded before first paint so Day/Night doesn't flash. Stored 'light' | 'dark', or nothing: follow the phone, also when it changes.
function applyTheme() {
  var t = null;
  try { t = localStorage.getItem("theme"); } catch (e) { /* storage blocked */ }
  if (!t) t = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", t);
  try { if (window.PuntualeApp) window.PuntualeApp.setTheme(t); } catch (e) { /* not in the Android app */ }
}
applyTheme();
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);
