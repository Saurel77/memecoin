// Appli Windows : un clic sur le logo ouvre une petite fenêtre (page GitHub, synchronisation, « Quitter »).
// Un point sur le logo signale un problème (rouge : synchronisation, orange : avertissement). Sans effet hors de l'appli.
(() => {
  const el = (t, txt, css) => { const e = document.createElement(t); e.textContent = txt || ""; e.style.cssText = css || ""; return e; };
  const post = (url, body) => fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})})
    .then(async r => { if (!r.ok) throw new Error(((await r.json()).errors || ["erreur"]).join(" ")); });
  const DEPOT = "https://github.com/Saurel77/memecoin";
  const sync = el("span"), info = el("div"), act = el("button", "Activer la synchronisation"), quit = el("button", "Quitter Memebot");
  const logo = document.querySelector(".logo"), point = el("span", "", "width:8px;height:8px;border-radius:50%;flex:none");
  const menu = el("dialog", "", "width:360px;max-width:calc(100vw - 32px);box-sizing:border-box;padding:20px;border-radius:14px;border:1px solid var(--line);background:#111216;color:var(--text);font-size:14px;line-height:1.5");
  menu.setAttribute("aria-label", "Memebot");
  const titre = el("div", "Ouvrir la page GitHub de Memebot ?", "font-size:16px;font-weight:700;margin-bottom:14px");
  const choix = el("div", "", "display:flex;gap:8px");
  const oui = el("button", "Ouvrir GitHub", "flex:1"), non = el("button", "Annuler", "flex:1");
  const bas = el("div", "", "display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-top:18px;padding-top:14px;border-top:1px solid var(--line);font-size:13px");
  oui.className = "primary"; quit.className = "danger"; quit.style.marginLeft = "auto"; point.hidden = true;
  choix.append(oui, non); bas.append(sync, act, info, quit); menu.append(titre, choix, bas);
  info.style.flexBasis = "100%"; info.style.order = "-1";
  oui.onclick = () => { window.open(DEPOT, "_blank", "noopener"); menu.close(); };
  non.onclick = () => menu.close();
  menu.onclick = e => {                                    // clic à côté de la fenêtre
    const c = menu.getBoundingClientRect();
    if (e.target === menu && (e.clientX < c.left || e.clientX > c.right || e.clientY < c.top || e.clientY > c.bottom)) menu.close();
  };
  function brancher() {
    document.body.append(menu); logo.append(point);
    logo.style.cursor = "pointer"; logo.tabIndex = 0; logo.setAttribute("role", "button"); logo.setAttribute("aria-haspopup", "dialog");
    logo.onclick = () => menu.showModal();
    logo.onkeydown = e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); menu.showModal(); } };
  }

  act.onclick = () => {
    menu.close();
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
      if (!menu.isConnected) brancher();
      sync.textContent = a.sync || ""; act.hidden = a.sync_active !== false; info.textContent = a.message || ""; info.hidden = !a.message;
      sync.style.color = a.sync_erreur ? "#ff8f8f" : "";
      info.style.color = a.alerte ? "#ffb84d" : "";
      point.hidden = !a.sync_erreur && !a.alerte; point.style.background = a.sync_erreur ? "#ff5c5c" : "#ffb84d";
      logo.title = a.sync_erreur ? a.sync : a.alerte ? a.message : "GitHub, synchronisation, quitter";
    } catch (e) { /* bot arrêté */ }
  }
  maj(); setInterval(maj, 10000);
})();
