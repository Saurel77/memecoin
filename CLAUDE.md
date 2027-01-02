# Memebot pump.fun — consignes pour Claude

Bot de trading de memecoins pump.fun (Solana), en Python. Lancement : raccourci Memebot (`installeur/memebot.pyw`),
interface sur http://localhost:8787. Le bot tourne **en simulation** (`general.mode: paper`).
L'utilisateur parle français : réponses, journaux et CHANGELOG en français.

## Objectif à long terme
Rendre le bot autonome : une IA qui ne dépend plus de seuils fixés à la main, mais adapte ses décisions
à la situation du marché (périodes actives ou calmes, types de coins qui marchent, résultats récents),
en restant sur les memecoins pump.fun. Plan par étapes : `PLAN_AUTONOMIE.md` (à valider par l'utilisateur
avant tout code ; tenir à jour l'état d'avancement).

## Garde-fous que l'IA ne doit JAMAIS pouvoir changer
- Perte maximale par trade et par jour, mise maximale (et nombre max de positions).
- Contrôles de sécurité de base : rug (RugCheck « rugged », risques graves), mint/freeze authority,
  Token-2022 dangereux, portefeuilles liés, créateur qui vend, créateurs bannis.
- Verrou du mode réel : `mode=live` + `LIVE_TRADING_CONFIRM` (bot/executors.py, main.py).
- Tout profil dont le nom commence par « claude » reste en simulation (`is_claude_profile`, bot/config.py).
Une partie apprise peut seulement **resserrer** ces limites, jamais les assouplir.
Valeurs du profil « claude » choisies par l'utilisateur : mise 0,1 SOL, stop −35 %, perte max par jour 50 %
(confirmée le 06/12/2026 — ne pas la « corriger »).
Sorties du profil « claude » activées par l'utilisateur le 14/12/2026 (2026.12.14-2, grille de `tools\sorties.py`) :
trailing 25 %, « ne décolle pas » à 30 s (x1,1). Pas prouvé sur le top 20 % de l'IA : suivre le résultat réel.

## Règles du projet
- **Ne plus modifier `config.yaml` sans demander avant** (consigne du 10/12/2026) : un nouveau réglage prend sa valeur
  par défaut dans `bot/config.py`.
- Tout reste gratuit : pas d'API payante (ni API X, ni IA payante). Sources actuelles : RPC Helius gratuit,
  PumpPortal (flux gratuit), DexScreener, GeckoTerminal, RugCheck, Jupiter (clé gratuite).
- Avant chaque nouvelle version : copie complète dans `backups\avant_<version>` (version = contenu de
  `VERSION`, format `AAAA.MM.JJ-n`), puis entrée en tête de `CHANGELOG.md` expliquant quoi et **pourquoi**
  (chiffres de l'analyse à l'appui), puis mise à jour de `VERSION`.
- Les nouveautés se testent d'abord sur le profil « claude » (profil 5), en simulation.
- Ne jamais écraser `config.yaml`, `profils/`, `mes-cles.txt`, `.env` ni `data/` lors d'une mise à jour.
- Ne jamais lire ni afficher le contenu de `mes-cles.txt` / `.env` (clés privées).
- Tests : `.venv\Scripts\python.exe -m unittest discover tests` avant de livrer (pas de pytest installé).
- Juger une stratégie : `.venv\Scripts\python.exe tools\replay.py` (banc de test, résultat net rejoué).
- Pas de nouvelle règle de décision sans preuve : comparaison en simulation contre le bot actuel, sur des
  coins jamais vus (période postérieure à celle qui a servi à régler), avec le résultat **net de frais**.

## Repères dans le code
- `bot/engine.py` : boucle principale, détection → pré-analyse → observation → achat → gestion des sorties.
- `bot/prescreen.py` (bundlers/snipers/insiders), `bot/linked.py` (portefeuilles liés),
  `bot/analyzer.py` (critères d'achat courbe / migrés), `bot/strategy.py` (règles de sortie).
- `bot/outcomes.py` : suivi après coup (30 min, bougies GeckoTerminal) → `data/outcomes.jsonl`.
- `bot/learn.py` : score appris (régression logistique) en mode fantôme → `data/model.json`.
- `bot/analysis.py` : onglet Analyse (taux de gagnants par filtre, propositions de réglages).
- `bot/guardrails.py` : garde-fous ; toute décision apprise doit passer par `clamp_size`, `clamp_stop`,
  `filter_overrides` (ne peuvent que resserrer).
- `bot/replay.py` : rejeu des sorties avec frais (« résultat net ») ; `bot/market.py` : contexte de marché
  (`data/market.jsonl`). Chaque ligne de `outcomes.jsonl` contient depuis le 06/12 : `net`, `snapshots`
  (photo à 20 s / 45 s), `fine_path` (prix toutes les ~5 s, 10 min), `context`, `policy`, `costs`.
- `bot/decider.py` : décideur IA par token (2026.12.07-1). À 20 s, résultat net prévu pour 3 sorties (EXITS),
  achat si espérance > marge validée, sinon « exploration » (10 % mieux classés). Branché dans
  `Engine._ai_step` (simulation + `ai.enabled` seulement) ; sécurité fixe devant lui ; règles en fantôme
  (`features.regles`) ; sortie par position (`Position.exit_name`, `Engine.exit_cfg_for`). État : `data/decider.json`.
  Une position de l'IA n'a pas la sortie « coin figé » (`AI_EXIT_COMMON`) ; sécurité (créateur, gros holder,
  liquidité) toujours active. Jamais de rachat : même mint, ou relance même nom + même lien X
  (`Engine._already_bought`, `Portfolio.bought_before`).
- Migrés en pause (2026.12.31-5, `OutcomeTracker.migrated_brake`) : pas d'achat tant que les 30 derniers migrés aux
  critères (prix du pool) ont un net moyen ≤ 0 ; `migrated.auto_brake`. Ne peut que resserrer. Depuis 2027.01.02-1 : mode
  réel seulement (l'utilisateur veut des achats en simulation).
- Vente propre aux migrés en simulation (2027.01.02-1, `strategy.migrated_exit_cfg`, `Position.exit_name` « migrés ») :
  tout à x1,3, stop ≤ 20 %, 15 min, sans « ne décolle pas ». Essai demandé par l'utilisateur, pas prouvé (70 coins,
  net encore négatif) : à rejuger à 150 trades.
- Sommet prévu (2026.12.30-1, `decider.fit_peak` / `peak_report`) : avis affiché, sans effet. Essai du 30/12 : ne pas
  s'en servir pour vendre ou choisir sans nouvelle preuve (plus de gagnants mais net pire).
- `bot/credits.py` : crédits Helius comptés par usage et par heure (`data/credits.jsonl`, calage dans
  `data/credits_state.json`). Tout nouvel appel Helius d'un fil à part doit être étiqueté (`credits.tagged`).
  Collecteur d'historique : réserve `HISTORY_HELIUS_RESERVE` (30 000 / cycle, `credits.HistoryBudget`), puis RPC
  public. Le bot en direct garde le reste de Helius (décision du 07/12/2026).
- `bot/history.py` + `tools/historique.py` : collecteur d'historique (2026.12.07-5) → `data/historique.jsonl`, même
  format que `outcomes.jsonl` (`source: "historique"`), état dans `data/historique_etat.json`. Lecture par
  l'historique groupé Helius (`getTransactionsForAddress`, plan gratuit, 10 crédits / 100 transactions) dans la
  réserve, sinon RPC public. Photo à 20/45 s recalculée comme le moteur (`LiveView`) ; 2 min détaillées puis
  bougies GeckoTerminal. Le décideur lit les deux fichiers (le direct prime sur un même coin).
  Trades bruts des 45 s aussi dans `outcomes.jsonl` depuis 2026.12.08-2 (`brut`, `source: "direct"`, sans bloc, avec
  `debut` = achats des premiers blocs). Anciennes lignes d'historique : `tools\historique.py --completer` (collecte arrêtée).
  Version 3 (2026.12.08-1) : `brut` (trades compacts `[âge, n° portefeuille, ±1, SOL, tokens, écart de bloc]`, 3 min en
  groupé / 45 s en public, + `premiers_acheteurs`), `historique.passe_createur`, photos 90 s / 3 min (groupé seulement).
- `tools/variables.py` : banc d'essai des nouvelles variables (créateur, déroulé, acheteurs, décision tardive, vente du
  créateur) : décideur avec / sans, jour suivant jamais vu, résultat net ; « prouvé » si ≥ 300 coins jugés, gain top 10 %
  et top 20 %, majorité de jours, IC 90 % > 0 → `data/variables_essai.json`. Rien n'est adopté sans accord.
- `bot/creators.py` (2026.12.08-2) : créateur officiel lu dans la courbe (octets 49-81, `SolanaRpc.curve_creators`),
  `CreatorIndex` (lancements, issues connues avant la décision), `CreatorWatch` (rafraîchi toutes les 30 min) : signal
  fantôme `fantome_createur` (≥ 2 coins morts vite), réévalué seul à 300 coins signalés jugés → `data/fantome_createur.json`
  + bandeau. Jamais appliqué sans accord. `tools/createurs.py` : créateurs des coins connus → `data/createurs.json`.
- `tools/decomposition.py` : où se perd l'argent (frais, glissement, entrée, sorties vs sortie idéale 5 min).
- `tools/sorties.py` : grille de sorties (stop jamais plus large que le profil), choisie sur les jours d'avant, jugée sur le
  jour suivant → `data/sorties_essai.json`. Photos du direct à 20 / 45 / 90 / 180 s (`SNAPSHOT_AGES`), brut à 45 s (`RAW_AGE`).
- `bot/fresh.py` (2026.12.08-2) : portefeuilles neufs (seuil `fresh_wallet_max_txs`) parmi les 20 premiers acheteurs
  sans créateur ni bundlers → `neufs_*` dans les photos 20 / 45 s (direct : `Engine.fresh`, 1 crédit par portefeuille,
  cache ; historique version 4). Variables candidates `decider.FRESH_FEATURES`, hors `FEATURES` sans preuve.
  Rattrapage des anciens coins : `tools/neufs.py` → `data/neufs_rattrapage.json` (RPC public ; PublicNode renvoie un
  historique tronqué, ne pas l'utiliser).
- Coûts simulés (2026.12.08-3, loyer 2026.12.10-1) : frais pump.fun 1,25 % + PumpPortal 0,5 % par côté, priorité
  (0,0001 SOL) + réseau par transaction, loyer du compte de tokens (`execution.token_account_rent_sol`, perdu tant que
  `LiveExecutor` ne ferme pas le compte),
  impact de l'ordre selon la mise (`replay.CURVE_IMPACT_PCT_PER_SOL`, mesuré par `tools/glissement.py`) + marge
  `paper.extra_slippage_pct` (0,5 %). `tools/decomposition.py --mises` : mises 0,1 / 0,2 / 0,5 SOL.
- Expérience réelle du décideur (2026.12.23-1, `decider.experience`) : achats de l'IA comparés au rejeu de leur sortie
  (exacte depuis 2026.12.23-1 : `features.ia.politique` ; sinon trades depuis `EXPERIENCE_SINCE`). Dès `EXPERIENCE_MIN`
  (30) trades, l'écart moyen réel − rejoué, s'il est négatif, est retiré de la validation avant de choisir une marge
  (plafond 15 pts) : ne peut que rendre l'IA plus prudente. Statut `experience` dans `data/decider.json`.
- `bot/late.py` (`LateWatch`) : compare seul l'achat à 20 s / 90 s / 3 min dès 300 coins jugés par âge
  (`tools\variables.py achat_tardif`) → `data/decision_tardive.json` + bandeau. Jamais appliqué sans accord.
- `tools/fills_migres.py` : achats / ventes simulés des migrés comparés au pool PumpSwap réel (même ordre rejoué sur les
  réserves juste avant, latence 0 / 1 / 2 s) → `data/fills_migres.json`. MC du journal = prix d'exécution
  (`Engine._fill_mcap_usd`, 2026.12.12-1) ; `t.mcap_usd` d'un migré peut venir de DexScreener, en retard.
  Vente simulée d'un migré : pool relu au moment de la vente (`Engine._reread_pool_for_sale`, 2026.12.12-2).
  Vente d'urgence d'un migré en simulation (stop, trailing, créateur, gros holder, liquidité) : exécutée 1,5 s après la
  décision (`PAPER_SALE_DELAY_SEC`, `Engine._pending_sales`, 2026.12.12-3).
  Depuis 2026.12.23-1 : TOUTE vente automatique simulée (objectif, paliers, « ne décolle pas »… ; courbe et migrés) est
  exécutée 1,5 s après la décision, au prix relu à ce moment-là (`NO_DELAY_KINDS` = vente manuelle seulement). Le rejeu
  fait pareil sur les points fins : vente au prix interpolé `replay.EXEC_LATENCY_SEC` (2 s) plus tard ; un stop sur
  point fin part du prix lu (plus de glissement forfaitaire de 10 %, gardé pour les bougies).
- Migrés (2026.12.29-1) : `fine_path` lu dans le pool (`Engine._fine_amm`, `SolanaRpc.get_many_amm_reserves`) et
  `ref_mcap_usd` = prix du pool. Les lignes migrées d'avant n'ont que des bougies et une référence DexScreener en retard :
  ne pas juger les sorties des migrés dessus. Réglage `migrated.observe_only` (défaut non) : suivre sans acheter.
- `bot/chart.py` (2026.12.13-1) : chart d'avant la décision, seconde par seconde depuis la création (champ `chart` de
  `outcomes.jsonl`, jusqu'à la photo à 3 min) ; `chart.of_row` la reconstitue à partir de `brut` pour les anciennes lignes
  (direct recalé sur la photo à 45 s). `tools/charts.py` : inventaire, `--rattraper N` (3 min par Helius, ≈ 68 crédits
  par coin → `data/charts_rattrapage.jsonl`). Piste « juger la chart » : `PLAN_AUTONOMIE.md` § 6.
- `tools/forme.py` (2026.12.13-2) : 15 variables de forme de la chart à 20 s (`shape`, `FORME_FEATURES`), AUC sans
  coins morts contre la market cap (aussi une variable à la fois) et résultat net du décideur avec / sans →
  `data/forme_essai.json`. Résultat du 13/12 : la forme fait moins bien que la market cap seule, rien n'est branché.
- `tools\replay.py --repli` (2026.12.13-3) : achat retardé (`replay.delayed_entry` : délai, ou repli de X % sous
  le prix de décision / le plus haut) contre achat à 20 s, 172 variantes choisies sur les jours d'avant →
  `data/repli_essai.json`. Juger au net PAR TRADE (sauter des coins n'est pas un gain). Résultat du 13/12 : le repli
  comme filtre attrape les coins qui continuent de baisser ; attendre aide sur tous les coins mais pas sur le
  top 20 % de l'IA.
- `tools/semblables.py` (2026.12.13-4) : « charts semblables » (chart de 0 à 20 s normalisée sur le prix à 20 s,
  50 voisins des jours d'avant, net médian) → `data/semblables_essai.json`. Résultat du 13/12 : AUC 0,595 contre
  0,714 pour la market cap ; étapes 2 à 4 négatives, l'étape 5 (suivi continu) n'est pas justifiée.
- `tools/selection.py` (2026.12.14-1) : ridge du décideur refaite à partir de sommes par jour (identique à
  `fit_ridge`, rapide sans numpy) ; `--etape 1` sélection pas à pas (emboîtée : refaite chaque jour avec les jours
  d'avant), `--etape 2` market cap au carré / tranches, `--etape 3` poids des jours → `data/selection_essai.json`.
  Résultat du 14/12 : rien de prouvé.
- `tools/nets_manquants.py` (2026.12.14-1) : résultat net des lignes d'avant le 06/12 (trade réel pour les achats,
  sinon bougies rejouées, relues chez GeckoTerminal si besoin) → `data/nets_rattrapage.jsonl`, sans toucher
  `outcomes.jsonl` ; lecture fusionnée `outcomes.load_results` / `merge_catchup` (utilisée par `tools\replay.py`).
- `bot/tweets.py` (2026.12.23-2, `TweetWatch`) : tweet rattaché au coin, MODE FANTÔME (aucune décision ne change).
  Lecture chez FxTwitter (`api.fxtwitter.com/2/status/:id`, `/2/profile/:pseudo` : gratuit, sans clé, non officiel ;
  joignable depuis le PC, pas depuis le shell de Claude) à la réception du lien puis vers 38 s (`SECOND_READ_AGE`) ;
  pause croissante après 3 échecs ou un 429. Variables `tw_*` dans les photos et la décision (engagement, auteur, média,
  nom / ticker / adresse dans le texte, liens) + répétition (`TweetIndex` : rang sur le même tweet, issues connues des
  coins précédents, coins de l'auteur sur 7 j, `nom_relances_24h`, `ticker_relances_24h`), âge du tweet tiré de son
  identifiant (`tweet_time`). Le tweet lui-même (texte, auteur, 1re et dernière lecture) : bloc `tweet` de
  `outcomes.jsonl`. Réglage `analysis.tweets` (défaut dans `bot/config.py`). Candidates : `decider.TWEET_FEATURES`,
  hors `FEATURES` sans preuve ; essai : `tools\variables.py tweet_repetition` (anciens coins aussi) et `tweet`
  (coins lus en direct). Résultat du 23/12 (répétition, 2359 coins) : rien de prouvé.
- `bot/trends.py` (2026.12.28-1, `TrendWatch`) : tendances (mots du nom / ticker) en mode fantôme, `tend_*` dans les
  photos ; candidates `decider.TREND_FEATURES`.
- `bot/kols.py` (2026.12.31-1, `KolWatch`) : traders connus (`bot/wallets_connus.json` + `data/wallets_suivis.json`), MODE
  FANTÔME. `kol_*` dans les photos (candidats `decider.KOL_FEATURES`) ; copie fictive de leurs trades de la courbe
  (`WalletStream` : 2e connexion Helius, `logsSubscribe` par wallet ; 2 lectures de prix par copie, plafond `DAY_CREDITS`)
  → `data/copies_wallets.jsonl`. `tools/wallets.py` : même étude sur les anciens coins. Résultat du 31/12 : copie −30 %
  net sur 67 allers-retours. Ne pas brancher d'achat sur ces wallets sans preuve ni accord. Adresses : seulement celles
  de comptes publics, relevées sur une source citée.
- `bot/situations.py` (2026.12.31-3) : objectif de la sortie « standard » choisi par l'IA selon la situation (`SITUATIONS`, de la
  plus précise à la plus large ; `TARGETS` x1,7 à x3), demande de l'utilisateur du 31/12 (« que ça soit elle qui choisisse »).
  Refait à chaque réentraînement (`decider.fit_situations`, état `situations` de `data/decider.json`) : plus haut que le profil
  seulement si l'IC par jours du gain est positif. Bonus / malus d'espérance réduit, seulement avec un trader connu. Simulation,
  stop et sécurité inchangés. Ajouter une situation = une ligne dans `SITUATIONS` + `matches`, puis rejouer jour par jour.
- `bot/devs.py` (2026.12.31-4, `DevWatch`) : passé du créateur lu sur pump.fun (`frontend-api-v3`, non officiel, sans clé ;
  50 coins par page, 200 au plus, triés par market cap) → `dev_lances`, `dev_migres`, `dev_migres_pct` dans les photos ; absent =
  inconnu. Rattrapage des coins déjà jugés → `data/devs.jsonl`. Classes `situations.DEVS` : objectif et bonus / malus appris,
  ajoutés à ceux de la situation (malus sur toutes les sorties), seulement si l'effet est net. Candidats `decider.DEV_FEATURES`.
  Non joignable depuis le shell de Claude (le navigateur intégré, oui). Distinct du signal fantôme de `bot/creators.py`.
- `bot/lives.py` (2026.12.31-3, `LiveWatch`) : qui est en live sur Twitch (champ `twitch` des wallets), par DecAPI (non officiel,
  gratuit ; une chaîne mal écrite répond « offline ») → `kol_live` dans les photos, `live` dans les copies, `data/lives.jsonl`.
  Absent = on ne sait pas. Non joignable depuis le shell de Claude.
- `bot/rattrapage.py` (2026.12.31-2, `CatchUp`) : même copie fictive pour les trades de `TRADERS` (decu) faits bot éteint, par
  l'historique groupé Helius (wallet, puis courbe filtrée par bloc : prix à +5 blocs) → mêmes lignes `copies_wallets.jsonl`
  avec `rattrapage: true` ; état et budget (`CATCHUP_CREDITS` par jour) dans `data/rattrapage_wallets.json`. Coins tirés au
  hasard quand le budget ne suffit pas : garder ce tirage, sinon la moyenne est faussée. Règles à garder identiques à
  `KolWatch.on_trade` (test `test_same_as_live_copy`). Pas encore vérifié contre le vrai Helius au 31/12.
- `bot/signals.py` (`SignalWatch`) + `tools/signaux.py` : essai automatique des candidats à 300 / 600 / 1200 coins
  mesurés ; proposé si prouvé deux fois de suite ; accepté par l'utilisateur → `decider.accepted_features`
  (`data/signaux.json`). L'IA n'ajoute jamais un signal seule.
- Réglages : `config.yaml` (communs) + `profils/profil-N.yaml` ; schéma dans `bot/config.py`.

## Appli Windows, mises à jour et synchronisation (depuis le 23/12/2026)
- **La référence du code est ce dépôt GitHub**, plus le dossier `memebot-pumpfun` d'un PC. Toute modification se fait ici,
  depuis n'importe quel PC ou conversation : tests, puis push sur `main`.
- Chaque push qui touche `app/`, `conf/` ou `installeur/` lance `.github/workflows/publier.yml` : tests, fabrication
  (`outils/fabriquer.py`), publication. Les PC installent la version à leur prochain lancement. Test en échec = rien n'est publié.
- Le dépôt est PUBLIC : jamais de clé, de `data/`, de `mes-cles.txt` ni d'information personnelle.
- `installeur/memebot.pyw` : lanceur stable, non remplacé par les mises à jour (seulement en réinstallant). `app/demarrage.py` :
  mise à jour, clés, synchro, lancement, fermeture. `app/appli/maj.py` : échange du code avec retour en arrière.
- `app/appli/sync.py` : réglages et données dans le dépôt privé `memebot-donnees` (release « sync »). Jamais de clés ; le mode
  réel / simulation ne se transmet pas. Un nouveau fichier de `data/` est synchronisé tout seul ; les historiques doivent
  rester en `.jsonl` ou `.csv` pour pouvoir être réunis entre deux PC.
- `app/bot/` ne doit jamais supposer une console (`input`, fenêtre noire) : l'appli n'en a pas.
- Une dépendance s'ajoute dans `app/requirements-appli.txt` avec sa version exacte.
- `config.yaml` et `profils/` d'un PC ne sont jamais écrasés par une mise à jour. `conf/` = réglages d'un premier démarrage.

## Pièges connus
- Le « gagnant » du suivi après coup (x1,5 avant −35 % sur bougies 1 min, depuis la market cap de décision)
  ignore frais, glissement et latence : il est plus optimiste que le P&L réel des trades simulés.
- Les coins « mort » (rejetés puis figés 15 s) sont des négatifs faciles : ils gonflent l'AUC du modèle.
  Évaluer sans eux, et sur les coins notés au moment de la décision.
- Avant le 06/12/2026, le bot arrêtait d'analyser pendant une position ; depuis, il observe sans acheter
  (« non acheté »), courbe seulement.
- Les lignes de suivi d'avant le 06/12 n'ont ni photo standard ni trajectoire fine ; seules celles depuis le
  04/12 au soir ont des bougies 1 min (`path`).
- Avant le 08/12/2026, deux défauts du moteur faussent les photos du direct : l'achat initial du créateur comptait
  deux fois dans son solde (créateur, top 10, plus gros %, « créateur a vendu » plafonné à 50 %) ; la pré-analyse
  ne lisait que 500 signatures et, derrière des bots spammeurs, ratait le bloc de création (bundlers 0 %).
  Les lignes d'historique (`historique.version` ≥ 2) sont calculées comme le moteur corrigé.
- Coins très actifs : plus de 5 000 signatures en quelques secondes (bots). La pré-analyse lit alors dans l'ordre
  (`SolanaRpc.get_first_signatures`, Helius seulement, 2026.12.30-2).
- Les favoris du décideur sont surtout des coins inertes (essai du 30/12 : 96 % de son top 10 % ne monte jamais au-dessus
  du prix à 20 s) : ne rien faire ne coûte que les frais. Classer par la chance de monter fait pire en net.
- Le RPC public de Solana n'accepte que ≈ 0,1 à 0,4 getTransaction par seconde (mesuré le 07/12).
- Peu de données : quelques jours, surtout en soirée. Se méfier de tout réglage tiré de < 300 coins.
