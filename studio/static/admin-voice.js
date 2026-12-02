// Hörprobe auf der Stimmen-Seite im Admin
(() => {
  const box = document.getElementById("voice-test");
  if (!box) return;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const btn = document.getElementById("voice-test-run"), player = document.getElementById("voice-test-audio");
  const err = document.getElementById("voice-test-error");
  btn.addEventListener("click", async () => {
    btn.disabled = true; btn.textContent = "Erzeugt …"; err.hidden = true;
    try {
      const res = await fetch(box.dataset.url, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ text: document.getElementById("voice-test-text").value }),
      });
      if (!res.ok) {
        let msg = `Fehler ${res.status}`;
        try { msg = (await res.json()).detail || msg; } catch (_) { /* kein JSON */ }
        throw new Error(msg);
      }
      if (player.src) URL.revokeObjectURL(player.src);
      player.src = URL.createObjectURL(await res.blob());
      player.hidden = false;
      player.play().catch(() => {});
    } catch (e) { err.textContent = e.message; err.hidden = false; }
    finally { btn.disabled = false; btn.textContent = "Anhören"; }
  });
})();
