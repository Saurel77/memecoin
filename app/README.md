# Memebot — bot de meme coins pump.fun (Solana)

Le bot repère les meme coins **tout juste créés** sur pump.fun (sur la bonding curve) et ceux
**qui viennent de migrer** vers leur pool de liquidité. Il les observe et les analyse, puis
achète ou passe son tour. Une fois en position, il ne s'occupe que de ce trade, jusqu'à la sortie.

Il démarre **en simulation** : aucun argent réel n'est utilisé.

> ⚠️ La très grande majorité des tokens pump.fun finissent à zéro et beaucoup sont des arnaques.
> Ce bot ne garantit aucun gain. Ce n'est pas un conseil financier.

---

## 1. Installation sur Windows (une seule fois)

1. Installe **Python** depuis [python.org](https://www.python.org/downloads/).
   **Pendant l'installation, coche « Add python.exe to PATH ».**
2. Dézippe le dossier `memebot` où tu veux (par ex. dans Documents).
3. Double-clique sur **`Lancer le bot.bat`**.
   La première fois, il installe ce qu'il faut (environ 1 minute) et crée le fichier `mes-cles.txt`.
4. Ouvre le fichier **`mes-cles.txt`** (double-clic, il s'ouvre dans le Bloc-notes) et remplis les clés :

| Ligne | Où l'obtenir | À quoi ça sert |
|---|---|---|
| `RPC_URL=` | Compte **gratuit** sur [helius.dev](https://www.helius.dev) → onglet RPC → copie la **première** ligne, « RPC URL » (`https://mainnet.helius-rpc.com/?api-key=…`). Pas besoin des deux autres. | **Indispensable** : le bot lit les achats/ventes de chaque token directement sur la blockchain, et fait ses contrôles anti-arnaque |
| `JUPITER_API_KEY=` | Clé gratuite sur [portal.jup.ag](https://portal.jup.ag) | Prix des tokens migrés |

**Tout est gratuit.** Les nouveaux tokens viennent du flux gratuit de PumpPortal. Les achats et ventes sont lus
directement sur la blockchain via ton RPC Helius : pas besoin de garder un terminal ouvert, et rien à payer.
Sans `RPC_URL`, le bot utilise le RPC public de Solana, qui refuse souvent ces abonnements : le bot ne voit alors
aucun trade et n'achète jamais. En haut de l'interface, le compteur « trades/min » doit être au-dessus de 0
dès que des tokens sont en observation. Sinon, un bandeau rouge explique quoi faire.

*(Le flux de trades payant de PumpPortal reste disponible dans Réglages → Sources de tokens, mais tu n'en as pas besoin.)*

Après avoir modifié `mes-cles.txt`, ferme la fenêtre du bot et relance-le.

## 2. Utilisation

Double-clique sur **`Lancer le bot.bat`**. Une fenêtre noire s'ouvre (c'est le bot, **laisse-la ouverte**),
puis l'interface apparaît dans ton navigateur à l'adresse **http://localhost:8787**.

- **Démarrer / Arrêter** (en haut à droite) : active ou désactive la recherche de nouveaux tokens.
  À l'arrêt, une position déjà ouverte **continue d'être surveillée** (stop-loss, etc.) jusqu'à sa vente.
- **Tableau de bord** : capital, position en cours (multiple, barre stop → objectif), tokens en observation,
  décisions du bot avec leurs raisons, historique des trades.
- **Clique sur le nom d'un token** pour l'ouvrir dans ton terminal (Terminal de pump.fun, ex-Padre, par défaut).
  Si la page ne s'ouvre pas au bon endroit, ou si tu utilises un autre terminal : ouvre un token dans ton terminal,
  copie l'adresse de la page, puis colle-la dans **Réglages → Général → Lien vers ton terminal** en remplaçant
  l'adresse du token par `{mint}`.
- **Vendre maintenant** : vend toute la position immédiatement (il faut cliquer deux fois pour confirmer).
- **Réglages** : tous les paramètres, appliqués dès que tu cliques sur « Enregistrer ».
- **Journal** : tout ce que fait le bot, en direct.

Fermer la fenêtre noire arrête le bot. Une position ouverte est sauvegardée et reprise au prochain lancement.
**Pendant que le bot est éteint, rien ne surveille ta position** : en simulation ce n'est pas grave,
en réel ça compte.

## 3. Ce que fait le bot

**Pré-filtres (bonding curve).** Le bot fait le tri avant d'observer un token :
- **Lien X / Twitter** : dès la création, il lit les infos du token. Par défaut, il n'étudie que les tokens
  **rattachés à un tweet précis** (lien `x.com/…/status/…`). Dans Réglages → Pré-filtres, tu peux aussi accepter
  n'importe quel lien X (profil, communauté) ou désactiver ce filtre. Le lien s'affiche, cliquable, dans les
  détails de l'analyse.
- **À la création**, il écarte les tokens dont le créateur s'est servi une trop grosse part.
- **Au bout de 8 secondes**, il écarte les tokens sans activité. Pour les autres, il relit sur la blockchain
  les tout premiers blocs du token et mesure trois choses :
  - **les bundlers** : d'autres portefeuilles qui achètent dans le même bloc que la création. C'est presque
    toujours le créateur déguisé.
  - **les snipers** : les achats des toutes premières secondes.
  - **les insiders** : les bundlers, plus les premiers acheteurs dont le portefeuille est « neuf »
    (5 transactions ou moins dans tout son historique), donc créé pour l'occasion.
- Au-delà des seuils (par défaut : 10 % de bundlers ou plus de 3 portefeuilles bundlers, 25 % de snipers,
  20 % d'insiders), le token est écarté d'office.
- Dans « Décisions du bot », l'interrupteur « afficher les écartés d'office » montre ces tokens et la raison
  de leur rejet.

Cette vérification passe par ton RPC : avec le RPC public, beaucoup de vérifications échouent et les tokens
concernés sont écartés par prudence. **Mets une clé Helius dans `mes-cles.txt`.**

**Observation (bonding curve).** Les tokens qui passent les pré-filtres sont observés pendant 30 s (réglable).
Le bot regarde le nombre d'acheteurs différents, le ratio achats/ventes, le volume, la market cap,
la concentration des portefeuilles, si le créateur vend et si le prix chute. Il **recalcule aussi la part
des insiders** au moment de décider : s'ils ont continué à accumuler, le token est rejeté. Si un critère
d'activité n'est pas encore rempli, il réessaie jusqu'à 2 minutes, puis abandonne.

**Tokens qui viennent de migrer.** Même principe, avec en plus la liquidité et la market cap (DexScreener),
le rapport RugCheck (holders, top 10, part du créateur, **part des insiders détectés par RugCheck**,
liquidité verrouillée, score de risque) et un test
d'achat-revente simulé sur Jupiter (anti-honeypot).

**Dans les deux cas**, il vérifie sur la blockchain que le créateur ne peut ni créer de nouveaux tokens,
ni bloquer les tiens.

**Une fois acheté**, il réévalue la position toutes les 3 secondes :

| Règle | Réglage par défaut |
|---|---|
| Objectif | À **x1,5**, il vend juste assez pour **récupérer ta mise**. Le reste est gratuit et suit la hausse. |
| Trailing stop sur le reste | Vend le reste s'il retombe de 30 % depuis son plus haut. |
| Perte max | Vend tout à **−35 %** de la mise. |
| Le créateur vend | Sortie immédiate s'il vend au moins 10 % de ses tokens. |
| Un gros holder vend | Sortie si un portefeuille qui détenait au moins 3 % de l'offre vend la moitié de son sac. |
| La liquidité chute | Sortie si elle baisse de 30 %. |
| Ne décolle pas | Sortie si le trade n'a jamais atteint x1,1 au bout de 10 minutes. |
| Durée max | 4 heures. |

Les valeurs sont calculées **frais inclus** : frais pump.fun, commission d'exécution, frais réseau et
pénalité de slippage simulée.

**Important :** −35 % est le seuil qui **déclenche** la vente, pas une garantie. Sur ces tokens, le prix
peut chuter de 60 % en une seconde. La vente se fait alors au prix disponible, donc plus bas.

## 3 bis. Profils et mode Dark

**Profils.** Dans Réglages → Profils, tu as 5 profils. Chacun garde ses propres réglages : filtres, analyse,
sorties, risque, mode Dark. Clique sur un profil pour voir ou modifier ses réglages, puis sur « Utiliser ce profil »
pour l'activer. Tu peux aussi changer de profil directement depuis la liste en haut de l'interface.
- « Renommer » change le nom du profil affiché.
- « Copier les réglages » remplace les réglages du profil affiché par ceux d'un autre.
- Le mode (simulation/réel), le capital de simulation et les frais sont **communs** à tous les profils.
- Le portefeuille est partagé : si tu changes de profil pendant une position, ce sont les règles de sortie
  du nouveau profil qui s'appliquent.

Les profils sont enregistrés dans le dossier `profils`.

**Mode Dark ☠.** C'est un interrupteur dans chaque profil (section « Mode Dark »). Une fois activé, le bot prend
énormément de risque :
- il achète beaucoup plus de tokens, beaucoup plus tôt (10 s d'observation) ;
- il accepte plus de bundlers, de snipers et d'insiders, et ne demande plus de tweet ;
- il vise x2 avec un stop à −50 %.

Toutes ces valeurs sont modifiables. Les contrôles de base restent actifs : le créateur ne peut ni créer de
tokens ni bloquer les tiens, et la revente doit être possible. Quand il est actif, un badge violet « MODE DARK »
s'affiche en haut.

**Mode Snipe ⚡.** C'est un interrupteur dans chaque profil (section « Mode Snipe »). Le bot décide environ 2 secondes
après la création d'un token, sans période d'observation. Il garde le filtre tweet, la part achetée par le créateur,
les bundlers du bloc de création, les premiers acheteurs et une market cap d'entrée maximale. Ce sont les sorties
(stop, créateur qui vend, « ne décolle pas » en 3 min) qui limitent ensuite les pertes. En réel, les snipers
professionnels passent avant toi : la simulation dégrade donc le prix d'achat de 5 % (réglable).

## 4. Juger les résultats

Laisse tourner la simulation **au moins 2 à 3 semaines** et vise **50 trades fermés minimum**. Ensuite :

```
.venv\Scripts\python.exe report.py
```

Ce rapport donne la réussite, le gain moyen, la perte moyenne et le *profit factor*, séparément pour
la bonding curve et pour les tokens migrés. **Si le profit factor reste sous 1, la stratégie perd de l'argent.**
Change alors **un réglage à la fois**, clique sur « Réinitialiser la simulation » et recommence.
Tous les trades sont aussi dans `data\trades_paper.csv` (ouvrable dans Excel).

## 5. Passer en réel (plus tard, et seulement si la simulation est rentable)

Le code du mode réel existe mais **n'a jamais été testé avec de l'argent réel**. Il faut le valider
d'abord avec de très petites mises. Les achats sur la bonding curve passent par PumpPortal, qui prend
une commission (0,5 % par défaut dans les réglages, à vérifier sur leur site). Les tokens migrés passent par Jupiter.

1. Crée un **portefeuille dédié** (jamais ton portefeuille principal) avec seulement ce que tu acceptes de perdre.
2. Dans une invite de commandes ouverte dans le dossier : `.venv\Scripts\python.exe -m pip install solders base58`
3. Dans `mes-cles.txt` : ta clé privée dans `WALLET_PRIVATE_KEY=` et `LIVE_TRADING_CONFIRM=JE_COMPRENDS_LES_RISQUES`.
4. Dans Réglages → Général → Mode : « Réel », mets une petite mise, enregistre et relance le bot.

Sans **les deux** verrous (mode Réel et la ligne de confirmation), le bot refuse de trader en réel.
**Ne partage jamais ton fichier `mes-cles.txt`.**

## 6. Problèmes fréquents

| Problème | Solution |
|---|---|
| « Python n'est pas installé » | Réinstalle Python en cochant « Add python.exe to PATH ». |
| Bandeau rouge « Aucun achat/vente reçu » ou « 0 trades/min » | `RPC_URL` absente ou incorrecte dans `mes-cles.txt` (colle l'URL Helius complète, avec `?api-key=`), puis relance le bot. |
| Bandeau rouge « le bot n'arrive pas à lire les transactions » | pump.fun a changé son format : envoie-moi `data\bot.log`. |
| « flux déconnecté » en haut | Le flux pump.fun (PumpPortal) est injoignable : le bot se reconnecte tout seul. Vérifie ta connexion. |
| Le port 8787 est déjà utilisé | Le bot tourne déjà dans une autre fenêtre. |
| Aucun achat depuis des heures | Normal si les critères sont stricts. Regarde « Décisions du bot » pour voir ce qui bloque. |

## 7. Mises à jour

Plus besoin de retélécharger le bot. Quand tu demandes une amélioration à Claude dans l'application de bureau,
avec ce dossier connecté, il modifie directement les fichiers. Ensuite :

1. **Ferme la fenêtre noire du bot**, puis **relance `Lancer le bot.bat`**.
2. C'est tout. Les nouvelles dépendances s'installent seules si besoin.

Ce qui n'est **jamais écrasé** : tes réglages (`config.yaml`), tes clés (`mes-cles.txt`) et ton historique (dossier `data`).
Quand une mise à jour ajoute un réglage, il apparaît automatiquement avec sa valeur par défaut, et tes valeurs
sont conservées.

Avant chaque mise à jour, l'ancienne version du code est copiée dans le dossier `backups`, pour pouvoir revenir
en arrière. La version installée est affichée en haut de l'interface, à côté de « MEMEBOT », et
`CHANGELOG.md` liste ce qui a changé.

## 8. Pour aller plus loin

- `tests\` : 45 tests hors ligne. Ils rejouent de faux flux pump.fun (achat, objectif, trailing, stop, créateur qui vend, bundlers, insiders, etc.).
  Lancement : `.venv\Scripts\python.exe -m unittest discover tests`
- Le cœur du code est dans `bot\` : `analyzer.py` (analyse), `strategy.py` (sorties), `engine.py` (moteur),
  `executors.py` (exécution), `config.py` (tous les paramètres et leurs libellés).
