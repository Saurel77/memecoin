// Appli Windows : bouton « Quitter », état de la synchronisation et des mises à jour. Sans effet hors de l'appli.
(() => {
  const el = (t, txt, css) => { const e = document.createElement(t); e.textContent = txt || ""; e.style.cssText = css || ""; return e; };
  const post = (url, body) => fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})})
    .then(async r => { if (!r.ok) throw new Error(((await r.json()).errors || ["erreur"]).join(" ")); });
  const bar = el("div", "", "display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;padding:7px 20px;font-size:13px;border-bottom:1px solid #8884");
  const sync = el("span"), info = el("span"), act = el("button", "Activer la synchronisation"), quit = el("button", "Quitter Memebot");
  quit.style.marginLeft = "auto";
  bar.append(sync, act, info, quit);

  act.onclick = () => {
    const d = document.createElement("dialog");
    d.style.cssText = "max-width:440px;padding:20px;border-radius:12px;border:1px solid #8886;background:#15181f;color:#eee;font-size:14px;line-height:1.5";
    const i = el("input", "", "width:100%;box-sizing:border-box;padding:9px;margin:12px 0;font-size:14px"); i.type = "password"; i.placeholder = "github_pat_…"; i.setAttribute("aria-label", "Jeton GitHub");
    const m = el("div", "Colle ton jeton GitHub (celui du dépôt privé des données). Il reste sur ce PC.");
    const ok = el("button", "Enregistrer"), no = el("button", "Annuler", "margin-left:8px");
    ok.onclick = () => post("/api/appli/jeton", {jeton: i.value.trim()})
      .then(() => { m.textContent = "Enregistré. Ferme puis relance Memebot : la synchronisation démarrera."; i.remove(); ok.remove(); no.textContent = "Fermer"; })
      .catch(e => { m.textContent = "Échec : " + e.message; });
    no.onclick = () => { d.close(); d.remove(); };
    d.append(m, i, ok, no); document.body.append(d); d.showModal();
  };
  quit.onclick = async () => {
    if (quit.dataset.sur !== "1") {
      quit.dataset.sur = "1"; quit.textContent = "Cliquer encore pour arrêter le bot";
      setTimeout(() => { quit.dataset.sur = ""; quit.textContent = "Quitter Memebot"; }, 4000);
      return;
    }
    try { await post("/api/quit"); } catch (e) { /* le bot s'arrête */ }
    document.body.replaceChildren(el("p", "Memebot s'arrête et envoie tes données. Tu peux fermer cette fenêtre.", "padding:40px;font-size:18px"));
  };
  async function maj() {
    try {
      const a = await (await fetch("/api/appli")).json();
      if (!a.appli) return;
      if (!bar.isConnected) { const t = document.querySelector(".ticker"); t ? t.after(bar) : document.body.append(bar); }
      sync.textContent = a.sync || ""; act.hidden = a.sync_active !== false; info.textContent = a.message || "";
      sync.style.color = a.sync_erreur ? "#ff8f8f" : "";
      info.style.color = a.alerte ? "#ffb84d" : "";
    } catch (e) { /* bot arrêté */ }
  }
  maj(); setInterval(maj, 10000);
})();
