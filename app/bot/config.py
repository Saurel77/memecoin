"""Paramètres du bot.

Le SCHÉMA ci-dessous est la source unique de vérité : il définit chaque paramètre,
sa valeur par défaut, son libellé et son aide (affichés dans l'interface),
ses bornes et son type. config.yaml est généré et relu à partir de lui.
"""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class F:
    key: str
    default: Any
    label: str
    help: str = ""
    kind: str = ""                 # bool | int | float | choice | list
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    options: list = field(default_factory=list)   # [(valeur, libellé)]
    advanced: bool = False
    essential: bool = False                        # affiché dans la vue simplifiée des réglages

    def __post_init__(self):
        if not self.kind:
            d = self.default
            self.kind = ("bool" if isinstance(d, bool) else "int" if isinstance(d, int)
                         else "float" if isinstance(d, float) else "list" if isinstance(d, list) else "str")


@dataclass
class S:
    key: str
    title: str
    description: str
    fields: list[F]


SCHEMA: list[S] = [
    S("general", "Général", "Mode de fonctionnement et démarrage.", [
        F("mode", "paper", "Mode", "Simulation : aucun argent réel. Réel : nécessite en plus la confirmation dans le fichier mes-cles.txt.",
          "choice", options=[("paper", "Simulation (paper)"), ("live", "Réel (live)")]),
        F("autostart", False, "Démarrer automatiquement", "Si désactivé, le bot attend que tu cliques sur « Démarrer » dans l'interface."),
        F("terminal_url", "https://trade.padre.gg/trade/solana/{mint}", "Lien vers ton terminal",
          "Adresse ouverte quand tu cliques sur le nom d'un token. {mint} est remplacé par l'adresse du token. "
          "Si la page ne s'ouvre pas bien : ouvre un token dans ton terminal, copie l'adresse de la page et remplace "
          "l'adresse du token par {mint}.", "str"),
        F("web_port", 8787, "Port de l'interface", "Adresse : http://localhost:PORT", min=1024, max=65535, advanced=True),
        F("open_browser", True, "Ouvrir le navigateur au lancement", advanced=True),
    ]),
    S("paper", "Simulation", "Paramètres du paper trading.", [
        F("starting_balance_sol", 2.0, "Capital fictif de départ", min=0.1, max=10000, step=0.1, unit="SOL"),
        F("extra_slippage_pct", 0.5, "Marge de slippage simulée",
          "Ajoutée à chaque achat et vente, en plus de l'impact de ton ordre sur la courbe (calculé selon la mise) : "
          "ton ordre arrive 1 à 3 s après ta décision, d'autres passent avant. Mesuré le 08/12 sur les trades réels : "
          "≈ 0 % en moyenne à l'achat, ≈ −0,1 à −0,3 % à la vente ; 0,5 % reste prudent.",
          min=0, max=20, step=0.1, unit="%"),
    ]),
    S("sources", "Sources de tokens", "Quels tokens le bot surveille.", [
        F("bonding_curve", True, "Tokens sur la bonding curve pump.fun",
          "Tokens tout juste créés (quelques secondes ou minutes). Très risqué, énormément d'arnaques."),
        F("migrated", True, "Tokens qui viennent de migrer",
          "Tokens qui ont terminé leur bonding curve et ont maintenant un vrai pool de liquidité."),
        F("trade_feed", "blockchain", "Source des achats/ventes",
          "Blockchain = gratuit, lu directement via ton RPC (clé Helius conseillée). "
          "PumpPortal = payant depuis mai 2026 (clé PUMPPORTAL_API_KEY + SOL sur leur portefeuille).",
          "choice", options=[("blockchain", "Blockchain (gratuit)"), ("pumpportal", "PumpPortal (payant)")]),
        F("max_watching", 40, "Tokens observés en même temps max",
          "Au-delà, les nouveaux tokens sont ignorés jusqu'à ce qu'une place se libère.", min=1, max=200, advanced=True),
    ]),
    S("prefilter", "Pré-filtres (avant observation)",
      "Contrôles faits dans les premières secondes d'un token de la bonding curve. Un token qui échoue est écarté "
      "d'office, sans être observé. Bundlers et insiders sont détectés sur la blockchain : un RPC privé (Helius) est conseillé.", [
        F("exclude_mayhem", True, "Ignorer les coins en Mayhem mode",
          "Coins lancés avec le « Mayhem mode » de pump.fun (un agent IA trade le coin pendant 24 h) : "
          "ils ne montent quasiment jamais. Écartés dès leur création.", essential=True),
        F("max_dev_initial_buy_pct", 10.0, "Achat initial du créateur max", "Part de l'offre achetée par le créateur au lancement.",
          min=0, max=100, step=0.5, unit="%"),
        F("x_link_filter", "tweet", "Lien X / Twitter obligatoire",
          "Lu dans les infos du token dès sa création. « Tweet » = seulement les tokens rattachés à un tweet précis "
          "(lien x.com/…/status/…). « N'importe quel lien X » accepte aussi un profil ou une communauté.",
          "choice", options=[("tweet", "Rattaché à un tweet"), ("x", "N'importe quel lien X"), ("aucun", "Pas de filtre")]),
        F("reject_if_metadata_unavailable", True, "Écarter si les infos du token sont illisibles",
          "Les infos (dont les liens) sont stockées sur IPFS, parfois lent. Si elles ne se chargent pas, le token est écarté.",
          advanced=True),
        F("prescreen_delay_sec", 8.0, "Délai avant la pré-analyse", "Temps laissé au token pour ses premiers trades.",
          min=2, max=120, step=1, unit="s"),
        F("min_buys_before_prescreen", 3, "Achats minimum avant la pré-analyse",
          "Un token sans activité à ce moment-là est écarté sans analyse on-chain (économise ton RPC). 0 = désactivé.",
          min=0, max=1000),
        F("max_bundle_pct", 10.0, "Bundlers max",
          "Part de l'offre achetée par d'autres portefeuilles dans le même bloc que la création "
          "(presque toujours le créateur déguisé, prêt à revendre).", min=0, max=100, step=0.5, unit="%"),
        F("max_bundle_wallets", 3, "Nombre de portefeuilles bundlers max", min=0, max=100),
        F("max_early_snipe_pct", 25.0, "Snipers max",
          "Part de l'offre achetée (hors créateur et bundlers) dans les premières secondes. Beaucoup = bots qui revendront sur toi.",
          min=0, max=100, step=1, unit="%"),
        F("snipe_window_sec", 3.0, "Fenêtre « snipers »", min=0.5, max=30, step=0.5, unit="s", advanced=True),
        F("max_insider_pct", 20.0, "Insiders max",
          "Part de l'offre détenue par des portefeuilles liés au lancement : bundlers + portefeuilles « neufs » "
          "parmi les tout premiers acheteurs. Recalculée au moment de la décision d'achat.",
          min=0, max=100, step=0.5, unit="%"),
        F("fresh_wallet_max_txs", 5, "Portefeuille « neuf » = au plus",
          "Nombre de transactions dans tout l'historique du portefeuille. Un portefeuille créé juste pour ce token est suspect.",
          min=1, max=50, unit="transactions"),
        F("insider_check_wallets", 8, "Premiers acheteurs vérifiés", "Les plus gros premiers acheteurs dont on vérifie l'historique.",
          min=0, max=30, advanced=True),
        F("reject_if_unverifiable", True, "Écarter si la vérification est impossible",
          "Si le RPC ne répond pas, le token est écarté par prudence."),
    ]),
    S("bonding", "Analyse — bonding curve", "Critères pour acheter un token encore sur la bonding curve.", [
        F("observe_sec", 30, "Durée d'observation avant décision", "Le bot regarde les trades pendant ce temps avant de juger.",
          min=5, max=900, unit="s"),
        F("max_watch_sec", 120, "Durée max de surveillance",
          "Si les critères « momentum » ne sont pas remplis, le bot réessaie jusqu'à cette limite puis abandonne.",
          min=10, max=3600, unit="s"),
        F("min_unique_buyers", 15, "Acheteurs différents minimum", min=0, max=1000),
        F("min_buys", 25, "Nombre d'achats minimum", min=0, max=5000),
        F("min_volume_sol", 5.0, "Volume minimum", min=0, max=1000, step=0.5, unit="SOL"),
        F("min_buy_sell_ratio", 1.3, "Ratio achats / ventes minimum", min=0, max=20, step=0.1),
        F("min_mcap_usd", 3000.0, "Market cap minimum",
          "En dollars. Un token pump.fun démarre à ~28 SOL et migre vers ~410 SOL ; le bot convertit avec le prix "
          "actuel du SOL.", min=0, max=1e8, step=500, unit="$"),
        F("max_mcap_usd", 15000.0, "Market cap maximum", "En dollars. Évite d'acheter trop tard sur la courbe.",
          min=0, max=1e8, step=500, unit="$"),
        F("max_stale_sec", 15, "Abandonner un coin mort au bout de",
          "Pendant l'analyse : si le coin n'a eu ni nouvel acheteur ni variation de market cap depuis ce temps, "
          "il est abandonné (souvent un coin mort). 0 = désactivé.", min=0, max=600, unit="s", essential=True),
        F("max_idle_sec", 8, "Abandonner si aucun trade pendant",
          "Pendant l'analyse : si le token n'a plus aucun achat ni vente depuis ce temps, il est abandonné.",
          min=2, max=600, unit="s"),
        F("reject_if_dev_sells", True, "Rejeter si le créateur vend pendant l'observation"),
        F("max_top10_pct", 40.0, "Top 10 portefeuilles max", "Part de l'offre détenue par les 10 plus gros portefeuilles (hors courbe).",
          min=0, max=100, step=1, unit="%"),
        F("max_single_wallet_pct", 10.0, "Plus gros portefeuille max", min=0, max=100, step=0.5, unit="%"),
        F("min_recent_change_pct", -10.0, "Variation min sur les 30 dernières secondes", "Évite d'acheter un token en train de chuter.",
          min=-100, max=100, step=1, unit="%"),
        F("require_socials", False, "Exiger un site / Twitter / Telegram", "Lit les métadonnées du token (plus lent)."),
    ]),
    S("migrated", "Analyse — tokens migrés", "Critères pour acheter un token qui vient de quitter la bonding curve.", [
        F("observe_only", False, "Observer sans acheter",
          "Activé = le bot analyse et suit toujours les coins migrés, mais n'en achète aucun. L'IA ne décide que sur la "
          "bonding curve : ces achats-là viennent des critères fixes ci-dessous."),
        F("auto_brake", True, "Pause automatique quand les migrés perdent (mode réel)",
          "N'agit pas en simulation. Activé = en réel, tant que les 30 derniers coins migrés qui remplissaient les critères auraient perdu de l'argent "
          "(frais compris), le bot les suit sans les acheter. Il reprend seul quand leur moyenne redevient positive."),
        F("own_exit", True, "Vente propre aux coins migrés (simulation)",
          "Activé = un coin migré est vendu en entier à l'objectif ci-dessous, sans « ne décolle pas ». Les sorties de "
          "sécurité restent. Désactivé, ou en mode réel : les sorties du profil."),
        F("exit_take_profit_multiple", 1.3, "Objectif des migrés (tout vendre)", "1,3 = +30 %.",
          min=1.01, max=100, step=0.05, unit="x"),
        F("exit_stop_loss_pct", 20.0, "Perte max d'un migré", "Jamais plus large que celle du profil.",
          min=1, max=95, step=1, unit="%"),
        F("exit_max_hold_minutes", 15.0, "Durée max d'un migré", min=1, max=10080, step=1, unit="min"),
        F("observe_sec", 45, "Durée d'observation avant décision", min=5, max=1800, unit="s"),
        F("max_watch_sec", 120, "Durée max de surveillance", min=10, max=7200, unit="s"),
        F("min_liquidity_usd", 8000.0, "Liquidité minimum", "En dessous, le token est rejeté immédiatement.",
          min=0, max=1e8, step=1000, unit="$"),
        F("min_mcap_usd", 15000.0, "Market cap minimum", "En dessous, le token est rejeté immédiatement.",
          min=0, max=1e10, step=1000, unit="$"),
        F("max_mcap_usd", 5000000.0, "Market cap maximum", min=0, max=1e10, step=10000, unit="$"),
        F("min_buys", 20, "Achats minimum depuis la migration", min=0, max=10000),
        F("min_buy_sell_ratio", 1.1, "Ratio achats / ventes minimum", min=0, max=20, step=0.1),
        F("min_holders", 100, "Holders minimum", min=0, max=100000),
        F("max_top10_pct", 35.0, "Top 10 holders max (hors pool)", min=0, max=100, step=1, unit="%"),
        F("max_creator_pct", 5.0, "Part du créateur max", min=0, max=100, step=0.5, unit="%"),
        F("max_insider_pct", 15.0, "Insiders max (détectés par RugCheck)",
          "Part de l'offre détenue par les portefeuilles que RugCheck identifie comme insiders.",
          min=0, max=100, step=0.5, unit="%"),
        F("min_lp_locked_pct", 90.0, "Liquidité verrouillée/brûlée minimum", min=0, max=100, step=1, unit="%"),
        F("max_rugcheck_score", 60.0, "Score de risque RugCheck max", "0 = sûr, 100 = très risqué.", min=0, max=100, step=1),
        F("max_roundtrip_loss_pct", 6.0, "Coût max d'un aller-retour simulé",
          "Le bot simule un achat puis une revente. Si ça coûte plus que ça (ou si la revente est impossible), il n'achète pas.",
          min=0, max=50, step=0.5, unit="%"),
    ]),
    S("safety", "Sécurité commune", "Contrôles on-chain appliqués à tous les tokens.", [
        F("require_mint_authority_revoked", True, "Exiger mint authority révoquée", "Sinon le créateur peut créer des tokens à l'infini."),
        F("require_freeze_authority_revoked", True, "Exiger freeze authority révoquée", "Sinon le créateur peut bloquer tes tokens."),
        F("reject_dangerous_token2022", True, "Rejeter les extensions Token-2022 dangereuses",
          "Délégué permanent, hook de transfert, taxe… permettent de te prendre ou bloquer tes tokens."),
        F("creator_blacklist", [], "Créateurs bannis", "Adresses de portefeuilles créateurs, une par ligne."),
        F("check_linked_wallets", True, "Repérer les portefeuilles liés (paquet découpé)",
          "Avant d'acheter, le bot regarde qui a financé les plus gros détenteurs : des portefeuilles financés par la "
          "même source appartiennent sans doute à la même personne, qui cache un gros paquet en le découpant. "
          "~5 s de vérification (pas en mode Snipe).", essential=True),
        F("max_linked_pct", 15.0, "Part max d'un groupe de portefeuilles liés",
          "Au-delà, le token est rejeté : une seule personne pourrait tout revendre d'un coup.",
          min=1, max=100, step=1, unit="%", essential=True),
    ]),
    S("position", "Mise et positions", "Combien le bot mise et combien de positions à la fois.", [
        F("trade_size_sol", 0.1, "Mise par trade", "Avec des mises trop petites, les frais mangent les gains.",
          min=0.001, max=100, step=0.01, unit="SOL"),
        F("migrated_size_pct", 100.0, "Mise sur les tokens migrés",
          "En % de la mise normale. Les tokens migrés se font plus souvent vider d'un coup (−95 % en une minute) : "
          "une mise plus petite limite la casse.", min=10, max=100, step=5, unit="%"),
        F("max_open_positions", 1, "Positions simultanées max", min=1, max=20),
        F("scan_while_in_position", False, "Continuer à chercher pendant une position",
          "Désactivé = le bot ne s'occupe que d'une chose à la fois : il gère sa position et ne regarde rien d'autre."),
        F("slippage_pct", 8.0, "Slippage max toléré", "Sur la bonding curve les prix bougent vite ; trop haut = attaques sandwich.",
          min=0.5, max=25, step=0.5, unit="%"),
        F("max_price_impact_pct", 3.0, "Impact prix max (tokens migrés)", min=0.1, max=50, step=0.1, unit="%"),
    ]),
    S("exit", "Sorties", "Quand le bot vend.", [
        F("take_profit_multiple", 1.5, "Objectif de prise de profit", "Multiple de la mise. 1,5 = +50 %.",
          min=1.01, max=100, step=0.05, unit="x"),
        F("take_profit_mode", "mise", "À l'objectif, vendre…", "",
          "choice", options=[("mise", "Juste assez pour récupérer la mise"), ("pourcentage", "Un pourcentage fixe"),
                             ("tout", "Toute la position")]),
        F("take_profit_sell_pct", 67.0, "Pourcentage vendu (si « pourcentage fixe »)", min=1, max=100, step=1, unit="%"),
        F("trailing_stop_pct", 30.0, "Trailing stop sur le reste",
          "Après la prise de profit, le reste est vendu s'il redescend de X % depuis son plus haut.",
          min=1, max=95, step=1, unit="%"),
        F("ladder_levels", ["5", "10"], "Paliers de vente (x le prix d'achat)",
          "Après l'objectif, le bot revend un morceau à chaque palier franchi pendant la montée, au lieu de tout "
          "garder jusqu'au trailing stop. Une valeur par ligne (ex. 5, 10). Vide = pas de paliers."),
        F("ladder_sell_pct", 25.0, "…part vendue à chaque palier", "En % de ce qu'il reste à ce moment-là.",
          min=1, max=100, step=1, unit="%"),
        F("trailing_tight_after_x", 4.0, "Resserrer le trailing au-delà de (x)",
          "Quand le prix a fait plus de X fois le prix d'achat, le trailing passe à la valeur ci-dessous. 0 = jamais.",
          min=0, max=1000, step=0.5, unit="x"),
        F("trailing_tight_pct", 25.0, "…trailing resserré", min=1, max=95, step=1, unit="%"),
        F("stop_loss_pct", 35.0, "Perte max sur la mise", "Sur des tokens très volatils la vente peut se faire un peu en dessous.",
          min=1, max=95, step=1, unit="%"),
        F("dev_sell_exit", True, "Sortir si le créateur vend"),
        F("dev_sell_exit_min_pct", 10.0, "…s'il vend au moins", "Part de ses propres tokens.", min=0, max=100, step=1, unit="%"),
        F("dev_sell_exit_min_supply_pct", 0.0, "…et si ce qu'il vend pèse au moins",
          "Part de l'offre totale vendue par le créateur. Un créateur qui n'a que 2 % de l'offre et revend au lancement "
          "fait peu bouger le prix : ce seuil évite de sortir pour rien. 0 = sortir dès qu'il vend.",
          min=0, max=100, step=0.5, unit="% de l'offre"),
        F("big_holder_exit", True, "Sortir si un gros holder vend"),
        F("big_holder_min_supply_pct", 3.0, "Gros holder = détient au moins", min=0.1, max=100, step=0.1, unit="% de l'offre"),
        F("big_holder_sell_pct", 50.0, "…et vend au moins", "Part de ses tokens vendue depuis ton achat.", min=1, max=100, step=1, unit="%"),
        F("liquidity_drop_exit", True, "Sortir si la liquidité chute"),
        F("liquidity_drop_pct", 30.0, "Chute de liquidité déclenchante", min=1, max=99, step=1, unit="%"),
        F("stall_exit", True, "Sortir si le coin se fige (élan perdu)",
          "Avant l'objectif, si plus personne de nouveau n'achète, que les ventes dépassent les achats et que le prix "
          "ne monte plus, le bot sort pour limiter la perte — même s'il est encore loin du stop. Tant que de nouveaux "
          "acheteurs arrivent ou que le prix remonte, il garde. (Bonding curve uniquement.)", essential=True),
        F("stall_window_sec", 60.0, "…élan mesuré sur", "Fenêtre glissante.", min=10, max=900, step=5, unit="s"),
        F("stall_grace_sec", 45.0, "…pas avant", "Temps laissé au coin juste après l'achat.", min=0, max=900, step=5,
          unit="s"),
        F("stall_min_new_buyers", 1, "…nouveaux acheteurs minimum pour garder",
          "En dessous (sur la fenêtre), l'élan est considéré comme perdu si en plus le flux est vendeur et le prix ne monte pas.",
          min=0, max=100),
        F("no_takeoff_exit", True, "Sortir si le token ne décolle pas"),
        F("no_takeoff_minutes", 10.0, "…au bout de", min=0.5, max=1440, step=0.5, unit="min"),
        F("no_takeoff_min_multiple", 1.1, "…s'il n'a pas atteint", min=0.5, max=10, step=0.05, unit="x"),
        F("max_hold_minutes", 240.0, "Durée max d'une position", "0 = pas de limite.", min=0, max=10080, step=5, unit="min"),
    ]),
    S("risk", "Gestion du risque", "Garde-fous globaux.", [
        F("paper_only", False, "Profil réservé à la simulation",
          "Si le bot est lancé en mode réel avec ce profil actif, il n'achète rien. Un profil dont le nom commence "
          "par « claude » est toujours réservé à la simulation."),
        F("max_daily_loss_pct", 10.0, "Perte max par jour", "Au-delà, plus aucun achat jusqu'au lendemain.", min=0.5, max=100, step=0.5, unit="%"),
        F("max_consecutive_losses", 4, "Pertes d'affilée avant pause", min=1, max=100),
        F("pause_after_losses_min", 30.0, "Durée de la pause", min=0, max=1440, step=5, unit="min"),
        F("sol_reserve", 0.05, "Réserve de SOL jamais utilisée", "Pour payer les frais.", min=0, max=100, step=0.01, unit="SOL"),
        F("timezone", "Europe/Paris", "Fuseau horaire", "Pour savoir quand commence une « journée ».", "str", advanced=True),
    ]),
    S("snipe", "Mode Snipe ⚡",
      "Achat dans les toutes premières secondes d'un token de la bonding curve, sans observation. Le bot ne garde "
      "que les signaux disponibles tout de suite (tweet, part du créateur, bundlers du bloc de création, premiers "
      "acheteurs). Les sorties (stop, créateur qui vend, « ne décolle pas ») limitent ensuite les dégâts.", [
        F("enabled", False, "Activer le mode Snipe",
          "Remplace l'observation par une décision en quelques secondes pour les tokens de la bonding curve.",
          essential=True),
        F("decision_sec", 2.0, "Décision au bout de", "Secondes après la création.", min=0.5, max=30, step=0.5, unit="s"),
        F("max_decision_sec", 8.0, "Abandon si pas de décision au bout de",
          "Si le tweet, les bundlers ou les premiers acheteurs ne sont pas connus à temps, le token est ignoré.",
          min=1, max=60, step=0.5, unit="s"),
        F("tweet_timeout_sec", 6.0, "Temps max pour lire le tweet", min=0.5, max=30, step=0.5, unit="s"),
        F("min_first_buys", 1, "Acheteurs minimum (hors créateur)", "Achats vus depuis la création, hors créateur.",
          min=0, max=100),
        F("max_entry_mcap_usd", 7000.0, "Market cap max à l'entrée", "Au-delà, le token a déjà trop monté pour un snipe.",
          min=0, max=1e7, step=500, unit="$"),
        F("check_bundles", True, "Vérifier les bundlers du bloc de création",
          "Lecture rapide de la blockchain (~1 s). Les seuils « Bundlers max » des pré-filtres s'appliquent."),
        F("no_takeoff_minutes", 3.0, "Sortir si ça ne décolle pas au bout de",
          "Remplace le réglage des sorties quand le mode Snipe est actif.", min=0.5, max=120, step=0.5, unit="min"),
        F("paper_latency_pct", 5.0, "Pénalité de latence (simulation)",
          "En réel, ton achat arrive après les snipers pros : le prix simulé est dégradé d'autant pour rester réaliste.",
          min=0, max=50, step=0.5, unit="%"),
    ]),
    S("ai", "Décideur IA 🤖",
      "À 20 s d'âge, l'IA estime pour chaque coin de la bonding curve le résultat net (frais compris) de trois "
      "façons de sortir (rapide, standard, coureur) et achète seulement si la meilleure est assez bonne. Elle remplace "
      "les seuils de l'observation (acheteurs, volume, ratio, market cap…), pas les contrôles de sécurité ni les "
      "garde-fous (mise, stop, perte max du jour). Simulation seulement : jamais en mode réel. Tant qu'aucune marge "
      "n'est rentable sur les jours passés, elle « explore » : elle achète ses 10 % de coins les mieux classés.", [
        F("enabled", False, "Laisser l'IA décider (simulation)",
          "Les règles du profil sont toujours évaluées, en fantôme, pour comparer. Sans effet tant que l'IA n'a pas "
          "assez de données (300 coins sur 2 jours) ou en mode réel.", essential=True),
    ]),
    S("analysis", "Suivi après coup",
      "Le bot note ce que deviennent les coins qu'il a achetés, rejetés ou écartés : le pic atteint après sa décision, "
      "le creux avant ce pic, et si l'objectif aurait été atteint avant le stop. Sert à l'onglet Analyse. "
      "Gratuit (GeckoTerminal), commun à tous les profils.", [
        F("enabled", True, "Suivre les coins après la décision"),
        F("drop_dead_after_sec", 15.0, "Ne plus suivre les coins rejetés morts après",
          "Après un rejet, si la market cap n'a pas bougé au bout de ce temps, le coin est considéré comme mort et "
          "n'est plus suivi (il ne compte plus dans l'Analyse). Coins de la bonding curve uniquement. 0 = tout suivre.",
          min=0, max=600, unit="s"),
        F("horizon_min", 30.0, "Durée du suivi",
          "Le pic est cherché sur cette durée après la décision. Le résultat arrive à la fin du suivi.",
          min=5, max=240, step=5, unit="min"),
        F("tweets", True, "Lire le tweet de chaque coin (mode fantôme)",
          "Pour chaque coin rattaché à un tweet, le bot lit le tweet (likes, vues, auteur, texte) chez FxTwitter "
          "(gratuit, sans clé) deux fois : au début et vers 40 s. C'est seulement noté pour l'apprentissage : "
          "aucune décision ne change. Si FxTwitter ne répond pas, le bot continue sans.", advanced=True),
        F("wallets", True, "Suivre les wallets de traders connus",
          "Le bot écoute les achats et ventes de traders connus (decu, Cupsey, Cented…) et mesure ce qu'aurait donné la "
          "copie de leurs trades, frais compris. Il ne les copie pas ; leur présence, et leur live Twitch s'il y en a un, "
          "servent d'indices à l'IA. Les trades de decu faits pendant que le bot était éteint sont relus après coup. "
          "Consomme au plus 4 500 crédits Helius par jour (3 000 en direct, 1 500 pour le rattrapage).", advanced=True),
        F("devs", True, "Lire le passé des créateurs",
          "Pour chaque coin observé, le bot lit sur pump.fun combien de coins le créateur a déjà lancés et combien ont migré. "
          "L'IA s'en sert pour noter le coin et choisir son objectif. Gratuit, sans crédits Helius.", advanced=True),
        F("observe_during_position", True, "Continuer d'observer pendant une position (sans acheter)",
          "Quand une position est ouverte et que « Continuer à chercher pendant une position » est désactivé, le bot "
          "continue quand même d'analyser les nouveaux coins de la bonding curve, sans jamais les acheter : ils sont "
          "notés « non acheté » et servent au suivi après coup. Les tokens migrés ne sont pas observés pendant une "
          "position (leurs vérifications sont lentes et retarderaient les sorties)."),
    ]),
    S("execution", "Frais et exécution", "Utilisés pour simuler les coûts réels.", [
        F("pump_fee_pct", 1.25, "Frais pump.fun par trade (bonding curve)", min=0, max=10, step=0.05, unit="%", advanced=True),
        F("router_fee_pct", 0.5, "Commission de l'outil d'exécution (bonding curve)", "PumpPortal en mode réel.",
          min=0, max=5, step=0.05, unit="%", advanced=True),
        F("network_fee_sol", 0.000005, "Frais réseau Solana par transaction", min=0, max=0.01, step=0.000001, unit="SOL", advanced=True),
        F("priority_fee_sol", 0.0001, "Frais de priorité par transaction", min=0, max=0.1, step=0.0001, unit="SOL", advanced=True),
        F("token_account_rent_sol", 0.00203928, "Loyer du compte de tokens (par coin acheté)",
          "Le 1er achat d'un coin crée un compte de tokens dans ton portefeuille (≈ 0,002 SOL). Récupérable seulement si "
          "le compte est fermé après la vente ; le bot ne le fait pas encore : compté comme perdu.",
          min=0, max=0.01, step=0.0001, unit="SOL", advanced=True),
        F("rpc_max_rps", 8.0, "Requêtes RPC max par seconde", "Selon ton offre RPC (Helius gratuit : ~10).",
          min=0.5, max=500, step=0.5, advanced=True),
        F("max_parallel_prescreens", 6, "Pré-analyses en attente max",
          "Au-delà, les nouveaux tokens attendent leur tour (puis sont écartés s'ils attendent trop).",
          min=1, max=50, advanced=True),
        F("quote_interval_sec", 3.0, "Fréquence de réévaluation d'une position", min=1, max=120, step=0.5, unit="s", advanced=True),
        F("jupiter_base_url", "https://api.jup.ag/swap/v2", "URL de l'API Jupiter", kind="str", advanced=True),
        F("pumpportal_ws", "wss://pumpportal.fun/api/data", "URL du flux PumpPortal", kind="str", advanced=True),
    ]),
]

SECTIONS = {s.key: s for s in SCHEMA}

# Réglages essentiels : les seuls affichés par défaut dans l'interface
ESSENTIALS = {
    "general": ["mode"],
    "sources": ["bonding_curve", "migrated"],
    "prefilter": ["x_link_filter", "exclude_mayhem", "max_bundle_pct", "max_insider_pct"],
    "bonding": ["observe_sec", "min_unique_buyers", "min_mcap_usd", "max_mcap_usd", "max_idle_sec"],
    "position": ["trade_size_sol"],
    "exit": ["take_profit_multiple", "stop_loss_pct", "trailing_stop_pct"],
    "risk": ["max_daily_loss_pct", "paper_only"],
    "snipe": ["enabled"],
}
for _s in SCHEMA:
    for _f in _s.fields:
        _f.essential = _f.key in ESSENTIALS.get(_s.key, [])

# ---------------------------------------------------------------------------
# Mode Dark : quand il est activé, ces réglages REMPLACENT ceux du profil.
# Les contrôles anti-arnaque de base (mint/freeze authority, test de revente) restent actifs :
# ils ne protègent pas du risque, ils évitent des pertes certaines.
# ---------------------------------------------------------------------------
DARK_OVERRIDES = [
    ("prefilter", "x_link_filter", "aucun"),
    ("prefilter", "max_dev_initial_buy_pct", 25.0),
    ("prefilter", "min_buys_before_prescreen", 1),
    ("prefilter", "max_bundle_pct", 35.0),
    ("prefilter", "max_bundle_wallets", 10),
    ("prefilter", "max_early_snipe_pct", 60.0),
    ("prefilter", "max_insider_pct", 45.0),
    ("prefilter", "reject_if_unverifiable", False),
    ("bonding", "observe_sec", 10),
    ("bonding", "max_watch_sec", 60),
    ("bonding", "min_unique_buyers", 5),
    ("bonding", "min_buys", 6),
    ("bonding", "min_volume_sol", 1.0),
    ("bonding", "min_buy_sell_ratio", 1.0),
    ("bonding", "min_mcap_usd", 2000.0),
    ("bonding", "max_mcap_usd", 25000.0),
    ("bonding", "max_idle_sec", 20),
    ("bonding", "reject_if_dev_sells", False),
    ("bonding", "max_top10_pct", 70.0),
    ("bonding", "max_single_wallet_pct", 25.0),
    ("bonding", "min_recent_change_pct", -30.0),
    ("migrated", "observe_sec", 15),
    ("migrated", "min_liquidity_usd", 4000.0),
    ("migrated", "min_mcap_usd", 8000.0),
    ("migrated", "min_holders", 30),
    ("migrated", "max_top10_pct", 60.0),
    ("migrated", "max_rugcheck_score", 85.0),
    ("position", "slippage_pct", 15.0),
    ("exit", "take_profit_multiple", 2.0),
    ("exit", "stop_loss_pct", 50.0),
    ("exit", "trailing_stop_pct", 40.0),
    ("exit", "dev_sell_exit_min_pct", 30.0),
    ("exit", "no_takeoff_minutes", 5.0),
    ("risk", "max_daily_loss_pct", 30.0),
    ("risk", "max_consecutive_losses", 8),
]


def _dark_section() -> S:
    fields = [F("enabled", False, "Activer le mode Dark", essential=True, help=(
                "Le bot prend énormément de risque : il achète beaucoup plus de tokens, plus tôt, avec moins de "
                "contrôles, et tient ses positions plus longtemps. Les valeurs ci-dessous remplacent alors celles "
                "du profil. Les contrôles de base (le créateur ne peut ni créer de tokens ni bloquer les tiens, "
                "revente possible) restent actifs."))]
    for sec, key, value in DARK_OVERRIDES:
        orig = next(f for f in SECTIONS[sec].fields if f.key == key)
        fields.append(F(f"{sec}__{key}", value, f"{SECTIONS[sec].title} › {orig.label}", orig.help, orig.kind,
                        orig.min, orig.max, orig.step, orig.unit, list(orig.options)))
    return S("dark", "Mode Dark ⚠️", "Mode à très haut risque. Quand il est activé, ces réglages remplacent ceux du profil.",
             fields)


SCHEMA.append(_dark_section())         # en dernier dans les réglages
SECTIONS = {s.key: s for s in SCHEMA}
GLOBAL_SECTIONS = ("general", "paper", "analysis", "execution")       # communs à tous les profils
PROFILE_SECTIONS = tuple(s.key for s in SCHEMA if s.key not in GLOBAL_SECTIONS)

# Paramètres déplacés d'une section à une autre (pour relire les anciens config.yaml)
MOVED = {("bonding", "max_dev_initial_buy_pct"): "prefilter", ("bonding", "max_early_snipe_pct"): "prefilter"}
# Valeurs par défaut changées par une mise à jour : si tu avais gardé l'ancienne valeur par défaut,
# elle est remplacée par la nouvelle ; si tu l'avais modifiée, ton choix est conservé.
DEFAULT_UPGRADES = {
    ("bonding", "observe_sec"): [(60, 30)], ("bonding", "max_watch_sec"): [(300, 120)],
    ("migrated", "observe_sec"): [(60, 45)], ("migrated", "max_watch_sec"): [(600, 300), (300, 120)],
    ("migrated", "min_liquidity_usd"): [(20000, 8000)], ("migrated", "min_mcap_usd"): [(50000, 15000)],
    ("dark", "migrated__min_liquidity_usd"): [(8000, 4000)],
    ("snipe", "tweet_timeout_sec"): [(4, 6)], ("snipe", "max_decision_sec"): [(6, 8)],
}
# Paramètres supprimés : ignorés s'ils sont encore dans un ancien config.yaml
DROPPED = {("bonding", "name_blacklist"), ("prefilter", "name_blacklist"),
           # market cap de la bonding curve : passée de SOL à $ (nouveaux réglages min_mcap_usd / max_mcap_usd)
           ("bonding", "min_mcap_sol"), ("bonding", "max_mcap_sol"),
           ("dark", "bonding__min_mcap_sol"), ("dark", "bonding__max_mcap_sol")}


def is_claude_profile(name: str) -> bool:
    """Profils de test de Claude : toujours réservés à la simulation."""
    return str(name or "").strip().lower().startswith("claude")


class ConfigError(ValueError):
    pass


class Section:
    def __init__(self, values: dict):
        self.__dict__.update(values)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


class Config:
    def __init__(self, data: dict | None = None):
        data = copy.deepcopy(data or {})
        self.warnings: list[str] = []
        for s in SCHEMA:
            vals = {f.key: copy.deepcopy(f.default) for f in s.fields}
            setattr(self, s.key, Section(vals))
        self._load(data)

    # --- chargement / validation ---
    def _load(self, data: dict):
        if not isinstance(data, dict):
            raise ConfigError("Le fichier de configuration est mal formé.")
        errors = []
        for old_s, key in DROPPED:
            if isinstance(data.get(old_s), dict):
                data[old_s].pop(key, None)
        for (old_s, key), new_s in MOVED.items():   # anciens fichiers de config
            if isinstance(data.get(old_s), dict) and key in data[old_s]:
                data.setdefault(new_s, {}).setdefault(key, data[old_s].pop(key))
        # Paramètres inconnus (fautes de frappe, ou retirés par une mise à jour) : ignorés, avec un avertissement
        unknown_sections = set(data) - set(SECTIONS)
        if unknown_sections:
            self.warnings.append(f"Section(s) inconnue(s) ignorée(s) : {', '.join(sorted(unknown_sections))}")
        for skey, values in data.items():
            if skey not in SECTIONS:
                continue
            sec = SECTIONS[skey]
            fields = {f.key: f for f in sec.fields}
            if not isinstance(values, dict):
                errors.append(f"« {skey} » doit contenir des paramètres")
                continue
            for k, v in values.items():
                if k not in fields:
                    self.warnings.append(f"Paramètre inconnu ignoré : {skey}.{k}")
                    continue
                try:
                    setattr(getattr(self, skey), k, coerce(fields[k], v))
                except ConfigError as exc:
                    errors.append(f"{sec.title} › {fields[k].label} : {exc}")
        errors += cross_checks(self)
        if errors:
            raise ConfigError("\n".join(errors))

    def to_dict(self) -> dict:
        return {s.key: getattr(self, s.key).to_dict() for s in SCHEMA}

    def defaulted_keys(self, data: dict) -> list[str]:
        """Paramètres absents du fichier (ajoutés par une mise à jour) : ils prennent leur valeur par défaut."""
        return [f"{s.key}.{f.key}" for s in SCHEMA for f in s.fields
                if f.key not in (data.get(s.key) or {})]

    @property
    def dark_enabled(self) -> bool:
        return bool(getattr(self, "dark").enabled)

    def effective(self) -> "Config":
        """Réglages réellement utilisés : ceux du profil, remplacés par le mode Dark s'il est activé."""
        data = self.to_dict()
        if data["snipe"]["enabled"]:
            data["exit"]["no_takeoff_minutes"] = data["snipe"]["no_takeoff_minutes"]
        if self.dark_enabled:
            for sec, key, _ in DARK_OVERRIDES:
                data[sec][key] = data["dark"][f"{sec}__{key}"]
        eff = Config(data)
        eff.warnings = []
        return eff

    def replace_with(self, other: "Config"):
        """Applique une nouvelle config « à chaud » (les autres modules gardent la même référence)."""
        for s in SCHEMA:
            setattr(self, s.key, getattr(other, s.key))

    @property
    def fee_per_tx_sol(self) -> float:
        return self.execution.network_fee_sol + self.execution.priority_fee_sol


def coerce(f: F, v):
    if f.kind == "bool":
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.lower() in ("true", "false", "oui", "non"):
            return v.lower() in ("true", "oui")
        raise ConfigError("doit être vrai ou faux")
    if f.kind in ("int", "float"):
        if isinstance(v, bool):
            raise ConfigError("doit être un nombre")
        try:
            num = float(str(v).replace(",", "."))
        except ValueError:
            raise ConfigError(f"« {v} » n'est pas un nombre") from None
        if f.min is not None and num < f.min:
            raise ConfigError(f"minimum {f.min:g}")
        if f.max is not None and num > f.max:
            raise ConfigError(f"maximum {f.max:g}")
        return int(round(num)) if f.kind == "int" else num
    if f.kind == "choice":
        allowed = [o[0] for o in f.options]
        if v not in allowed:
            raise ConfigError(f"valeurs possibles : {', '.join(allowed)}")
        return v
    if f.kind == "list":
        if isinstance(v, str):
            v = [x.strip() for x in v.replace(",", "\n").splitlines()]
        if not isinstance(v, list):
            raise ConfigError("doit être une liste")
        return [str(x).strip() for x in v if str(x).strip()]
    return str(v)


def cross_checks(cfg: Config) -> list[str]:
    errs = []
    b, m = cfg.bonding, cfg.migrated
    if b.min_mcap_usd > b.max_mcap_usd:
        errs.append("Bonding curve : market cap minimum > maximum")
    if b.observe_sec > b.max_watch_sec:
        errs.append("Bonding curve : durée d'observation > durée max de surveillance")
    if m.min_mcap_usd > m.max_mcap_usd:
        errs.append("Tokens migrés : market cap minimum > maximum")
    if m.observe_sec > m.max_watch_sec:
        errs.append("Tokens migrés : durée d'observation > durée max de surveillance")
    if "{mint}" not in cfg.general.terminal_url:
        errs.append("Le lien vers le terminal doit contenir {mint}")
    if not cfg.sources.bonding_curve and not cfg.sources.migrated:
        errs.append("Active au moins une source de tokens")
    if cfg.exit.no_takeoff_min_multiple >= cfg.exit.take_profit_multiple and cfg.exit.no_takeoff_exit:
        errs.append("Le seuil « ne décolle pas » doit être inférieur à l'objectif de prise de profit")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(cfg.risk.timezone)
    except Exception:
        errs.append(f"Fuseau horaire inconnu : {cfg.risk.timezone}")
    return errs


# --- fichier ---
def build_config(data: dict) -> tuple[Config, bool]:
    """Construit la config à partir d'un fichier, en appliquant les mises à jour.
    Renvoie (config, faut-il réécrire le fichier ?)."""
    upgraded = []
    for (sec, key), steps in DEFAULT_UPGRADES.items():
        for old, new in steps:
            if isinstance(data.get(sec), dict) and data[sec].get(key) == old:
                data[sec][key] = new
                upgraded.append(f"{sec}.{key} : {old} → {new}")
    cfg = Config(data)
    added = cfg.defaulted_keys(data)
    cfg.warnings.extend(f"Valeur par défaut mise à jour : {u}" for u in upgraded)
    needs_save = bool(added or cfg.warnings)
    cfg.warnings.extend(f"Nouveau réglage (valeur par défaut) : {k}" for k in added)
    return cfg, needs_save


def read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data if isinstance(data, dict) else {}


def load_config(path: str | Path) -> Config:
    """Fichier unique (ancien format, et tests)."""
    path = Path(path)
    if not path.exists():
        cfg = Config()
        save_config(cfg, path)
        return cfg
    cfg, needs_save = build_config(read_yaml(path))
    if needs_save:
        # Mise à jour : on réécrit le fichier pour y faire apparaître les nouveaux réglages
        # (tes valeurs actuelles sont conservées, les paramètres supprimés disparaissent)
        save_config(cfg, path)
    return cfg


def _yaml_value(v) -> str:
    return yaml.safe_dump(v, default_flow_style=True, allow_unicode=True).strip().removesuffix("...").strip()


def save_config(cfg: Config, path: str | Path, sections=None, title: str = ""):
    """Écrit un fichier de réglages avec les libellés en commentaire (lisible à la main aussi)."""
    path = Path(path)
    lines = [f"# {title or 'Paramètres du bot'} — modifiables depuis l'interface (http://localhost:8787)",
             "# ou directement ici (relance le bot ensuite).", ""]
    for s in SCHEMA:
        if sections is not None and s.key not in sections:
            continue
        sec = getattr(cfg, s.key)
        lines.append(f"# ===== {s.title} — {s.description}")
        lines.append(f"{s.key}:")
        for f in s.fields:
            val = getattr(sec, f.key)
            comment = f.label + (f" ({f.unit})" if f.unit else "")
            if f.kind == "choice":
                comment += " — " + " | ".join(o[0] for o in f.options)
            lines.append(f"  {f.key}: {_yaml_value(val)}   # {comment}")
        lines.append("")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, path)


def schema_for_ui() -> list[dict]:
    out = []
    for s in SCHEMA:
        out.append({
            "key": s.key, "title": s.title, "description": s.description,
            "scope": "global" if s.key in GLOBAL_SECTIONS else "profile",
            "fields": [{
                "key": f.key, "label": f.label, "help": f.help, "kind": f.kind, "min": f.min, "max": f.max,
                "step": f.step, "unit": f.unit, "options": f.options, "advanced": f.advanced, "default": f.default,
                "essential": f.essential,
            } for f in s.fields],
        })
    return out
