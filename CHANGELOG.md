# Journal des versions

## 2027.01.02-1 — les coins migrés sont de nouveau achetés en simulation, avec leur propre façon de vendre

**Quoi.** En simulation :
- plus de pause automatique sur les migrés (elle ne sert plus qu'en mode réel) ;
- un migré est vendu **en entier à +30 %** (x1,3), stop −20 %, au plus 15 min, sans « ne décolle pas ».
Les sorties de sécurité, la mise et les coins de la courbe ne changent pas. Réglage « Vente propre aux coins migrés ».

**Pourquoi.** Demandé le 02/01 : continuer d'essayer les migrés (argent fictif) et améliorer le pourcentage de gagnants.
Rejeu des migrés suivis depuis le 29/12 (prix du pool, frais compris), sorties actuelles → nouvelles :
- 33 coins qui remplissaient les critères : gagnants 18 % → 52 % ; net par trade −5,6 % → −6,6 % ;
- dont les 16 depuis le 31/12 : gagnants 12 % → 50 % ; net −8,1 % → −2,8 % ;
- 70 migrés, refusés compris : gagnants 16 % → 51 % ; net −10,8 % → −8,9 %.
**Limites.** Peu de coins, et la variante a été choisie parmi 16 sur ces mêmes coins : le vrai résultat sera sûrement
moins bon. **Le net reste négatif** : on gagne plus souvent, des gains plus petits (+30 %) face à des pertes de −20 % et
plus. Les critères d'achat n'ont pas été touchés : aucun ne trie de façon stable (254 trades réels).

## 2026.12.31-5 — les coins migrés se mettent en pause quand ils perdent

**Quoi.** Tant que les 30 derniers coins migrés qui remplissaient les critères auraient perdu de l'argent (frais
compris), le bot les suit sans les acheter (« non acheté : migrés en pause »). Il reprend seul quand leur moyenne
redevient positive. Réglage « Pause automatique quand les migrés perdent » (tokens migrés), activé par défaut. Rien
d'autre ne change : courbe, IA, stop, mise et contrôles de sécurité.

**Pourquoi.** Demandé le 31/12 (améliorer les conditions d'achat). 236 trades de coins migrés depuis le 29/11 :
perte chaque semaine, −10,9 % en moyenne, −1,56 SOL simulés ; −5,8 % encore depuis le 28/12. Les critères fixes ne
trient pas : depuis le 29/12 au soir, achetés −6,3 % et rejetés −6,6 % (68 coins). Appliquée au passé, sans rien
connaître d'avance, la pause aurait évité 205 trades qui ont perdu 0,86 SOL (avec 10, 20 ou 50 coins au lieu de 30 :
de 0,66 à 1,03 SOL). Éviter une perte n'est pas gagner : le bot fera surtout moins de trades.
**Aussi essayé, rien d'adopté.** Acheter des coins refusés (tous les motifs perdent, aucun jour sur 7 n'est positif
pour les principaux) ; passé du créateur comme variable de l'IA (+0,5 pt au mieux, pas prouvé).

## 2026.12.31-4 — le passé du créateur compte : coins déjà lancés et part de coins migrés

**Quoi.**
- Pour chaque coin observé, le bot lit sur pump.fun (gratuit, sans clé, sans crédits Helius) combien de coins le créateur a
  déjà lancés et combien ont migré. Affiché sur les coins (🧑‍💻) et dans le détail des décisions.
- L'IA range le créateur dans une classe : premier coin ; 1 à 4 coins sans migration ; 5 coins ou plus sans migration ; moins de
  10 % de migrés ; 10 % ou plus ; au moins la moitié sur 10 coins ou plus. Pour chacune, à chaque réentraînement, elle mesure le
  résultat net et règle un bonus ou un malus sur le coin, et l'objectif de vente. Un malus peut empêcher un achat. Rien ne bouge
  avant 30 coins sur 5 jours et un écart net (IC 90 %).
- Rattrapage : les ≈ 2 980 créateurs des coins déjà jugés sont lus une fois, en tâche de fond (moins d'une heure environ), puis
  l'IA se réentraîne aussitôt. On ne compte que les coins lancés avant le coin jugé.
- Simulation seulement ; stop, mise et contrôles de sécurité inchangés. Réglage avancé « Lire le passé des créateurs ».

**Pourquoi.** Demandé le 31/12. Avec les seuls coins vus par le bot, on ne peut pas juger : 8 coins jugés dont le créateur avait
un coin migré connu, d'où la lecture sur pump.fun. Vérifié le 31/12 : 8 coins migrés retrouvés sur 10 sont bien marqués migrés,
les 2 autres créateurs n'ont plus de coin listé. Sur 56 coins pris au hasard, environ la moitié des créateurs lancent leur premier
coin et moins de 1 sur 10 en a déjà fait migrer un. Un taux élevé n'est pas forcément bon : un créateur a 65 coins migrés sur 65,
d'où une classe à part. Contrôle : avec un passé tiré au hasard, l'IA ne change aucun réglage.
**Limites.** Effet pas encore connu. Au-delà de 200 coins, le nombre de migrés est un minimum. pump.fun retire des coins morts.

## 2026.12.31-3 — l'IA choisit son objectif selon la situation ; traders en live ; 25 traders de plus

**Quoi.**
- À 20 s, l'IA reconnaît la situation du coin : trader connu en live, plusieurs traders connus, trader connu présent, coin
  déjà au-dessus de 8 000 $, marché actif, marché calme, ou le reste. Pour chacune, à chaque réentraînement (3 h), elle choisit
  seule entre l'objectif du profil (x1,5), x1,7, x2, x2,5 et x3. Elle ne monte que si le gain est sûr sur les mêmes coins, et
  revient d'elle-même au profil sinon. Une situation encore trop rare suit la plus proche.
- Avec un trader connu, elle ajoute aussi un bonus ou un malus à l'espérance du coin, selon ce que ces coins ont donné.
- Lives Twitch : le bot vérifie toutes les 2 min environ qui est en live (decu, Cented, AlxCooks, Scharo ; DecAPI, gratuit et
  sans clé). 🔴 sur les coins et dans la carte « Traders connus », où une chaîne peut être donnée avec un nouveau wallet. « On ne
  sait pas » n'est jamais pris pour « hors ligne ». Kick, X et YouTube : pas de lecture gratuite sans clé.
- 83 traders (85 adresses) au lieu de 58 : Casino, Scharo, Latuche, Limfork, AlxCooks, Kreo, Loopierr, Doji, Jidn…
- Simulation seulement ; stop, mise et contrôles de sécurité inchangés. Personne n'est copié.
- Corrigé : accepter un signal « trader connu » aurait empêché le bot de redémarrer (2026.12.31-1, jamais publiée).

**Pourquoi.** Demandé le 31/12. Mesuré sur 3 278 coins jugeables par l'IA :
- trader connu présent (48 coins) : x1,5 → −13,5 % net, x1,7 → −7,5 %, x2 → −7,6 %, x3 → −18,5 %. Elle part donc à x1,7, bonus +5,5 pts ;
- ailleurs, aucun objectif plus haut n'est sûr : elle garde x1,5. Avec 5 à 7 jours de données elle montait à tort à x1,7 sur les
  coins ordinaires (−0,1 pt) : 10 jours exigés sans trader connu ;
- rejoué jour par jour, le résultat de l'IA ne change pas (−10,6 %) : elle n'achète presque aucun coin avec un trader connu
  (1 sur 48). Le live n'a pas encore d'historique : il s'apprend à partir de maintenant.
Les coins au-dessus de 8 000 $ sont à +6,1 % net, mais le gain vient du 07/12 et de deux coins : pas une règle.

## 2026.12.31-2 — copie de decu mesurée aussi quand le bot est éteint

**Quoi.**
- Au lancement puis toutes les 30 min, le bot relit sur la blockchain ce que decu a fait pendant qu'il était éteint (3 jours
  en arrière au plus) et refait la même copie fictive qu'en direct : achat ≈ 2 s après lui, vente ≈ 2 s après la sienne,
  frais compris (`bot/rattrapage.py`). Un coin déjà copié en direct n'est jamais compté deux fois.
- Carte « Traders connus » : résultat de la copie de decu en SOL à la mise du profil, jour par jour.
- **Aucun achat du bot ne change**, le solde simulé n'est pas touché. Au plus 1 500 crédits Helius par jour, en plus des
  3 000 du direct. Coupé par le même réglage (« Suivre les wallets de traders connus »).

**Pourquoi.** Demandé le 31/12 : le PC ne tourne pas 24 h/24 et decu trade une centaine de coins par jour. Sur sa page Cielo du
31/12 : 3 015 coins en 30 jours, +26,7 %, tenue médiane 19 s. Cielo annonçait environ 200 $ de gain à le copier sur 3 jours,
alors que l'essai du 31/12 sur 67 allers-retours rapides de traders connus donnait −30 % net par copie : il faut mesurer.
Un budget limité ne permet pas de lire tous ses coins : ils sont tirés au hasard dans la période, pour ne pas fausser la moyenne.

## 2026.12.31-1 — traders connus : leurs wallets sont suivis, la copie est mesurée (mode fantôme)

**Quoi.**
- 58 traders connus (60 adresses publiques : decu, Cupsey, Cented, theo, trunoest, Ansem…) dans `bot/wallets_connus.json`.
  Ajouts et retraits dans l'onglet Analyse, carte « Traders connus » (`data/wallets_suivis.json`).
- Étiquette 👑 sur les coins qu'ils ont achetés, et trois signaux à l'essai pour l'IA (combien, SOL achetés, revend déjà).
- Copie fictive : achat environ 2 s après leur achat, vente environ 2 s après leur vente, frais compris, avec un verdict par
  trader à partir de 30 copies sur 3 jours. **Aucun achat du bot ne change**, et le solde simulé n'est pas touché.
- Au plus 3 000 crédits Helius par jour (réglage avancé « Suivre les wallets de traders connus » pour couper).

**Pourquoi.** Demandé le 31/12. Essai sur les coins déjà enregistrés (`tools/wallets.py`, données du 10 au 30/12) :
- coins achetés par un trader connu avant la décision : x1,5 dans 35 % des cas contre 20 % pour les autres, mais
  −17,4 % net (84 coins), comme les coins de market cap voisine sans eux (−17,6 %, 29 % de x1,5) ;
- copie de 67 allers-retours de moins de 45 s : eux +6,1 % avant frais, la copie −24,7 % avant frais et −30,1 % net. Leur
  achat fait monter le prix que paie le suiveur, leur vente fait baisser celui auquel il revend ;
- signaux ajoutés à l'IA : « pas prouvé » (420 coins jugés).
C'est peu de coins, et seulement les allers-retours rapides : d'où la mesure en direct avant toute décision.

## 2026.12.30-2 — coins très actifs : vérification qui n'échoue plus

**Quoi.** Quand des bots noient l'historique d'un coin, la transaction de création n'était pas retrouvée et le coin
était refusé (« création introuvable »). Le bot lit maintenant l'historique dans l'ordre, depuis la création
(méthode Helius, 10 crédits, seulement dans ce cas). **Tous les contrôles restent les mêmes** : le coin est juste
vérifié au lieu d'être écarté sans l'être.

**Pourquoi.** 73 coins refusés ainsi au 30/12 (dont 50 du 27 au 29). Parmi les 63 rejouables depuis le 20/12,
36 % montent de x1,5 après 20 s, contre 2 à 17 % pour les autres motifs de refus. Les acheter tous perdrait encore
(−5 à −13 % selon la sortie) : ce n'est pas un gain promis, c'est une panne en moins.

## 2026.12.30-1 — l'IA donne son avis sur le sommet d'un coin

**Quoi.** Pour chaque coin de la bonding curve qu'elle note, l'IA estime jusqu'où il peut monter (« x1,4 ≈ 9 800 $ ·
chance de x1,5 : 18 % · de x2 : 9 % »), affiché dans le détail de la décision. L'onglet Analyse montre ce que ces
prévisions valent sur des jours jamais vus. **Avis seulement : aucun achat ni aucune vente ne change.**

**Pourquoi.** Essai du 30/12 sur 2 730 coins jugés jour par jour : le cinquième jugé le plus prometteur fait x1,5 dans
21 % des cas contre 1 % pour le moins prometteur, mais la hauteur annoncée est très sous-estimée (x1,2 prévu, x2,2
atteint en médiane par les gagnants). Vendre au sommet prévu ne change le net que de moins de 1 point ; choisir les
coins par leur chance de monter donne 19 à 30 % de gagnants mais perd davantage par trade (−11 à −16 % contre −9 %).
Des modèles à arbres (forêt, boosting) ne font pas mieux que le modèle actuel.

## 2026.12.29-1 — coins migrés : vrai prix suivi, et réglage « observer sans acheter »

**Quoi.**
- Coins migrés : prix lu dans le pool toutes les ~5 s pendant 10 min (comme sur la bonding curve), et market cap de
  référence du suivi = prix du pool au moment de la décision. Les deux trajectoires d'un même coin restent séparées.
- Nouveau réglage, **désactivé par défaut** : Réglages → Analyse — tokens migrés → « Observer sans acheter ».
  Rien ne change tant qu'il n'est pas activé.

**Pourquoi.** Le 29/12, les 13 trades étaient tous des migrés achetés par les critères fixes (0 gagnant, −17,8 % en
moyenne). Depuis le début : −19 % par trade sur 88 migrés avant le 14/12, −6 % sur 111 depuis. Aucun filtre simple
(market cap, ratio, achats, heure) n'est positif sur les deux moitiés des 196 achats vérifiés. Et leur suivi après
coup ne permettait pas de juger une autre sortie : référence écartée de plus de 25 % du prix payé sur 46 achats sur 196,
bougies d'une minute seulement, rejeu des règles actuelles à +54 % là où le résultat réel était de −3 %.

## 2026.12.28-1 — tendances du moment, réévaluation automatique des signaux, lecture des profils

**Quoi.**
- Tendances (observation seulement) : noms et tickers qui montent sur 1 h / 6 h / 24 h, nombre de comptes X
  différents (« série » si un seul), issues des coins précédents connues avant la décision. Carte dans l'onglet Analyse.
- Signaux à l'essai : tweet, répétition et tendances essayés à 300, 600, 1200 coins mesurés (hors premier jour), jours
  jamais vus, résultat net, dans un processus à part. Proposé seulement si prouvé à deux paliers de suite ; l'IA ne
  l'utilise qu'après un clic sur « Accepter » (`data/signaux.json`), retirable.
- Profils X : nouvel essai sur l'ancienne adresse si la v2 répond « introuvable » ; un refus n'est plus pris pour un
  compte absent ; le code de la réponse est gardé.

**Pourquoi.** Soirée du 27/12 : 459 coins mesurés, 4,9 % de gagnants, trop peu pour une règle. 141 lectures de profil
sur 180 répondaient « introuvable », y compris pour des comptes existants (cause pas encore confirmée).

## 2026.12.23-2 — collecte des tweets des coins (mode fantôme)

**Quoi.** Pour chaque coin de la bonding curve rattaché à un lien X, le bot lit le tweet chez FxTwitter (gratuit, sans
clé) deux fois : dès qu'il a le lien, puis vers 38 s. Il note, sans rien changer à ses décisions :
- l'engagement (likes, reposts, réponses, citations, favoris, vues), par minute d'âge du tweet, et sa vitesse entre
  les deux lectures ;
- l'auteur : abonnés, certification, âge du compte, bio « crypto », compte qui porte le nom du coin ;
- le contenu : vidéo / photo, langue, longueur, nom / ticker / adresse du coin dans le texte, liens externes, GitHub ;
- la répétition : rang du coin sur le même tweet, coins de la dernière heure sur ce tweet, issues des coins précédents
  connues avant la décision, coins lancés sur les tweets du même auteur (7 j), relances du même nom / ticker (24 h) ;
- l'âge du tweet à la création du coin (lu dans son identifiant, connu même si FxTwitter ne répond pas).
Le tweet lui-même (texte, auteur, lectures) est gardé dans `outcomes.jsonl` (bloc `tweet`) pour d'autres analyses.
Compteur « tweets lus » en bas de la page. Réglage avancé « Lire le tweet de chaque coin » (activé par défaut).

**Pourquoi.** Tu veux que l'IA juge les tweets (coin répétitif, tweet intéressant, vrai projet). L'engagement au moment
de la décision ne se rattrape pas après coup : il faut le noter en direct dès maintenant, puis le prouver.
Ce que disent déjà les anciennes données (lien X des décisions passées, 2359 coins jugés au net, sortie standard) :
- 1043 des 1279 coins à tweet sont lancés moins de 5 min après le tweet ;
- tous les groupes perdent environ 10 % : 1er coin d'un tweet −12,0 % (1038), 2e −9,6 % (125), 6e et plus −10,9 % (46) ;
  ticker déjà lancé 3 fois ou plus en 24 h : −11,1 % et 4,7 % de trades gagnants (contre 7,4 % sans relance) ;
- ajoutée au décideur, aucune variable de répétition n'est prouvée sur des jours jamais vus (meilleure : « auteur :
  coins morts vite », +1,7 pt sur le top 20 %, 3 jours gagnés sur 15).
Les variables lues chez FxTwitter seront jugées de la même façon dès 300 coins jugés (`tools\variables.py tweet`).

## 2026.12.23-1 — correctifs, expérience réelle du décideur, simulation plus réaliste

- Apprentissage du score qui plantait (« int too large to convert to float ») ; comptage des trades qui plantait
  (« deque mutated during iteration »).
- Le décideur compare ses vrais trades au rejeu de leur sortie : 40 trades, prévu −4,8 %, rejoué −9,7 %, réel −13,9 %.
  Dès 30 trades, l'écart (s'il est négatif) est retiré avant de choisir la marge : l'IA ne peut que devenir plus prudente.
- Toutes les ventes automatiques simulées partent 1,5 s après la décision, au prix relu ; le rejeu vend 2 s plus tard.
