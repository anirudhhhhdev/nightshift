// Keeps the page current without losing what someone is typing or has opened.
const page = location.pathname;
if (page === "/" || page.startsWith("/tasks/") || page.startsWith("/projects/")) {
  setInterval(async () => {
    const main = document.getElementById("main");
    const typing = main.contains(document.activeElement) && document.activeElement.matches("input,textarea,select,button,summary");
    const dirty = [...main.querySelectorAll("textarea,input:not([type=hidden])")].some((f) => f.type === "checkbox" ? f.checked !== f.defaultChecked : f.value !== f.defaultValue)
      || [...main.querySelectorAll("select")].some((s) => s.selectedIndex !== Math.max(0, [...s.options].findIndex((o) => o.defaultSelected)));
    if (document.hidden || typing || dirty || main.querySelector("details[open]")) return;
    try {
      const reply = await fetch(page, { headers: { Accept: "text/html" } });
      if (reply.redirected) return location.reload();
      if (!reply.ok) return;
      const next = new DOMParser().parseFromString(await reply.text(), "text/html").getElementById("main");
      if (next && next.innerHTML !== main.innerHTML) main.replaceWith(next);
    } catch { /* offline: try again next time */ }
  }, 8000);
}
document.addEventListener("submit", (e) => {
  const question = e.target.dataset.confirm;
  if (question && !confirm(question)) e.preventDefault();
});
