# Changelog

## 0.10.0

### Added
- **Objectif de charge et heure de départ lus dans la voiture** : deux nouveaux
  champs par véhicule. L'EMS suit la limite de charge et l'heure réglées dans la
  voiture, et garde la dernière valeur connue si elle est injoignable. Les
  valeurs fixes (« Fixed target », « Ready by ») servent si la voiture n'en donne
  pas : chaque champ est indépendant.
- La carte du véhicule affiche l'objectif et l'heure utilisés.

## 0.9.1

### Fixed
- **Le chargeur n'est plus bloqué quand aucune voiture n'est branchée** (modes
  Auto, Eco et Cheap) : l'EMS laisse son interrupteur activé, et le réactive s'il
  l'avait coupé. Dès qu'une voiture est branchée, les règles habituelles
  reprennent au cycle suivant. Nécessite le capteur « branché » du véhicule ;
  s'il est indisponible, le chargeur reste en pause comme avant.

## 0.9.0

### Added
- **Bouton « Charger [voiture] »** (un par véhicule) : charge la voiture tout de
  suite, sans attendre le créneau prévu, dans tous les modes. S'arrête quand la
  voiture atteint son SOC cible ou est débranchée, à l'heure choisie ou sur
  demande. En Auto, l'EMS continue de gérer la batterie.
- **Bouton « Forcer la décharge »** de la batterie, en modes Manuel et Arrêt.

### Changed
- « Forcer la charge » n'est plus affiché qu'en modes Manuel et Arrêt : dans les
  autres modes, l'EMS gère déjà la batterie.

## 0.8.0

### Added
- **Bouton « Forcer la charge »** sur l'onglet Live : 30 min, 1 h, 2 h, 3 h ou
  jusqu'à batterie pleine (12 h maximum). Fonctionne dans tous les modes, y
  compris Manuel et Arrêt. La charge s'arrête à l'heure prévue, au SOC max, en
  recliquant ou en changeant de mode, puis l'EMS reprend le mode choisi. Elle
  survit à un redémarrage de l'add-on.

## 0.7.4

### Added
- **Rafraîchissement automatique du « RC Timeout » (Solis)** : l'onduleur annule
  seul une charge ou décharge forcée après 5 minutes par défaut. Tant que l'EMS
  veut la maintenir, il réécrit la commande (registre 43135) avant l'échéance,
  toutes les 3 minutes environ. Si l'EMS s'arrête, l'onduleur reprend
  donc son fonctionnement normal. Détection automatique de l'intégration
  `solis_modbus` ; désactivé avec plusieurs onduleurs et en modes Manuel et
  Arrêt. L'intervalle de mise à jour doit rester inférieur à 4 minutes.

## 0.7.3

### Added
- **Historique en un clic** : cliquer sur un chiffre du tableau de bord (solaire,
  réseau, maison, batterie, véhicules, compteurs kWh, décisions) ouvre la
  fenêtre d'historique de Home Assistant pour l'entité correspondante.

### Fixed
- **Charge forcée coupée à chaque cycle (Solis)** : l'EMS allumait « RC Force
  Battery Charge » puis éteignait « RC Force Battery Discharge ». Ces deux
  interrupteurs partagent le même registre de l'onduleur (43135) : éteindre la
  décharge annulait donc la charge. L'EMS n'éteint plus un interrupteur déjà
  éteint, et envoie toujours l'allumage en dernier. La décharge forcée et la
  réserve sont protégées de la même façon.

## 0.7.2

### Fixed
- **Modes Manuel et Arrêt** : l'EMS n'envoie plus aucune commande aux
  interrupteurs de la batterie (charge, décharge, réserve) ni des bornes de
  recharge. Avant, la décision « idle » de ces modes **éteignait les
  interrupteurs de la batterie à chaque cycle** (toutes les 60 s par défaut),
  ce qui annulait tout pilotage manuel. Les mesures, le plan 24 h et les
  capteurs `sensor.ha_ems_*` continuent d'être mis à jour.
- Un changement de mode en cours de cycle ne laisse plus passer une décision
  calculée dans l'ancien mode.

### Changed
- En mode Manuel, la raison affichée l'indique clairement : « Manual mode —
  EMS not controlling the battery or EV chargers ».

## 0.7.1

### Added
- **Limites de batterie liées à une entité** : puissance max de charge, de
  décharge, SOC min et SOC max peuvent chacun suivre une entité Home Assistant
  (`sensor`, `number` ou `input_number` — typiquement les réglages de
  l'onduleur) au lieu d'une valeur fixe. Puissance en W, kW ou A (convertie
  avec la tension batterie, 51,2 V par défaut). La valeur fixe sert de secours
  si l'entité est indisponible, et une plage de SOC incohérente est ignorée.
- Les valeurs effectives sont affichées dans la carte Batterie (🔗 = lue depuis
  une entité) ; le plan 24 h est recalculé dès qu'elles changent.

### Fixed
- Un sélecteur d'entité vidé dans les paramètres efface bien le lien (avant,
  le champ vide était ignoré et l'ancienne entité restait).

## 0.7.0

### Changed
- **Nouveau planificateur 24 h optimal** : l'heuristique « N heures les moins
  chères / 4 heures les plus chères » est remplacée par une **programmation
  dynamique** sur l'état de charge, qui calcule le plan de batterie au coût
  minimal pour la facture réelle (`a × EPEX + b` à l'achat et à la revente).
  - Résolution **15 minutes** (pas natif EPEX) au lieu de l'heure.
  - Tient compte du **rendement aller-retour** : plus de recharge réseau quand
    l'écart de prix ne couvre pas les pertes.
  - Arbitre entre **stocker le solaire** et **l'exporter** selon le vrai prix de
    revente.
  - Nouvelle action **« Réserve » (standby)** : garde l'énergie pour les créneaux
    plus chers au lieu de la dépenser dès que la maison consomme.
  - Le plan est recalculé **toutes les 15 minutes** depuis le SOC réel (au lieu
    de 30 minutes), en tâche de fond.
  - Le tableau du plan affiche le **coût prévu et l'économie** par rapport à la
    même journée sans batterie ; `/api/forecast` expose par créneau le SOC
    prévu, l'échange réseau et le coût, plus un résumé `summary`.
- **Le plan est la seule source de décision en mode AUTO** : les règles par
  seuils (bon marché / cher / look-ahead) ne servent plus que de secours quand
  aucun plan n'existe. Elles ne peuvent plus contredire le plan.
  Garde-fous temps réel : limites de SOC, surplus solaire imprévu toujours
  stocké, et une charge *solaire* prévue ne force jamais une charge réseau si un
  nuage passe.

- **Prévision de consommation : saisons et habitudes** :
  - au démarrage (et quand on change le capteur de consommation maison),
    l'add-on **importe jusqu'à 13 mois de statistiques long terme** de Home
    Assistant (moyennes horaires conservées à vie par le recorder), complétées
    par l'historique détaillé des 10 derniers jours ;
  - chaque jour passé « vote » pour la prévision avec un poids selon sa
    ressemblance au jour prévu : **récence**, **même jour de la semaine**
    (habitudes), **type de jour** (semaine / samedi / dimanche ou **jour
    férié** — BE, FR, NL, DE) et, à partir d'un an, **même période de l'année**
    (saison : chauffage, pompe à chaleur, éclairage) ;
  - **médiane pondérée** : une journée inhabituelle ne fausse pas la prévision ;
  - **le modèle s'améliore tout seul** : chaque nuit, il se teste sur les 4
    dernières semaines (prévision de chaque jour avec les seules données
    d'avant, comparée à la réalité) et ajuste l'importance de la récence, des
    habitudes et de la saison pour **votre** maison. L'erreur obtenue est
    affichée sous le plan (« erreur prévision conso ») ;
  - **correction en cours de journée** : si les 3 dernières heures ont été
    au-dessus ou en dessous de la prévision (invités, télétravail, absence),
    les heures suivantes suivent, puis l'effet s'estompe ;
  - historique conservé **13 mois**, compacté en une moyenne par heure ;
  - le forfait 500 W ne sert plus que s'il n'existe **aucun** historique.

- **Recharge des véhicules électriques revue** :
  - **planification** : la recharge est placée sur les **créneaux les moins
    chers avant l'heure de départ** (le solaire qui serait exporté compte au
    prix de revente), au lieu de démarrer dès 21 h quel que soit le prix. Si
    les prix jusqu'au départ ne sont pas encore publiés, l'add-on attend ;
  - **plus de marche/arrêt en boucle au soleil** : le surplus est calculé
    **hors voiture** (le capteur maison l'incluait, la recharge annulait le
    surplus et s'arrêtait au cycle suivant) ;
  - la recharge solaire démarre seulement si le surplus couvre la **puissance
    minimale du chargeur** (1,4 kW par défaut), continue tant qu'il en couvre la
    moitié, et chaque décision est **tenue au moins 5 minutes** ;
  - un **SOC indisponible** n'est plus lu comme 0 % (ce qui déclenchait une
    fausse « recharge urgente ») ;
  - détection **branché / débranché** par un capteur dédié ou par la puissance
    mesurée, au lieu de « SOC < 100 % » ;
  - la **batterie maison ne se vide plus dans la voiture** pendant une recharge
    réseau ;
  - l'interrupteur du chargeur n'est commandé que **quand il doit changer**
    (plus d'appel on/off toutes les minutes) ;
  - la raison de chaque décision s'affiche sur la carte du véhicule et dans
    l'attribut `reason` de `sensor.ha_ems_ev_<nom>_decision`.
- **La recharge de la voiture est retirée de la consommation maison** apprise
  (sinon la prévision apprenait de faux pics), quand un capteur de puissance
  du véhicule est configuré.

### Added
- Par véhicule : **capteur de puissance de recharge** (recommandé),
  **capteur « branché »** (optionnel) et **puissance minimale** du chargeur.
- Réglages **Rendement aller-retour** (85 %), **Coût d'usure batterie**
  (0,02 €/kWh déchargé) et **Export batterie vers le réseau** (désactivé par
  défaut) dans le groupe *Forecast & Panel*.
- Le plan est aussi recalculé immédiatement après un changement de tarif,
  de limites de SOC ou de puissance batterie.

## 0.6.12

### Fixed
- **L'onglet actif est mémorisé** : au rafraîchissement de la page, l'add-on
  revenait toujours sur « Live » parce que HA Ingress recharge l'iframe sans le
  `#hash`. L'onglet courant est désormais aussi enregistré dans `localStorage` et
  restauré au chargement (Live / Consommation / Analyse / Paramètres).
- **Amorçage de la calibration solaire (ombrage structurel)** : une cellule
  (heure × mois) jamais apprise démarrait à 1,0 et n'était mise à jour que les
  jours de ciel clair (résidu ≥ 0,80). Une maison dont la production journalière
  reste sous ce seuil (ombrage marqué, salissures, mauvaise orientation) était
  lue comme « nuageuse » chaque jour et restait bloquée à 1,0 indéfiniment.
  Désormais une cellule neuve est **amorcée** dès la première journée valide à
  partir du ratio observé (quelle que soit la météo) ; une fois la cellule
  renseignée, le résidu ciel-clair redevient ~1 et le filtre rejette correctement
  les vraies journées nuageuses.

## 0.6.11

### Added
- **Sélecteur de période façon Home Assistant** (page Consommation) : un popover
  avec préréglages (Aujourd'hui, Hier, Cette semaine, Ce mois, Ce trimestre,
  Cette année, 7/30/365 derniers jours, 12 derniers mois) **et** un calendrier de
  sélection de plage. La granularité des barres s'adapte à la durée (horaire pour
  un jour, journalière jusqu'à ~10 semaines, mensuelle au-delà). Toute la page
  (cartes Réseau/Maison/Solaire/Batterie/Revenu/Dépenses/Total **et** les deux
  graphes) suit la période choisie. Les flèches ◀ ▶ décalent la plage de sa propre
  durée. Nouveau paramètre d'API `start`/`end` sur `/api/energy/history`.
- **Courbe « Net » sur le graphe Prix payé** : une ligne (revenu − coût) par barre,
  sur la même échelle € que les barres revenu/coût.

### Changed
- **Signe du Total** : le total net est désormais affiché du point de vue de
  l'utilisateur — **positif quand on gagne** de l'argent (vert), **négatif quand on
  paie** (rouge), au lieu d'un « coût net » toujours positif.

## 0.6.10

### Changed
- **Créneau EPEX en cours en bleu (dashboard principal)** : sur le graphe
  Day-ahead du tableau de bord principal, le créneau actuel passe de l'orange
  (`rgba(245,158,11)`, confondu avec un prix élevé) au **bleu** (`rgba(37,99,235)`)
  avec une bordure bleu foncé, hors du dégradé vert→rouge des prix. Aligne le
  comportement sur le graphe EPEX de la page Energy (0.6.x).

## 0.6.9

### Fixed
- **Tests de calibration solaire** : mise à jour de `test_solar_calib.py` pour la
  nouvelle API. `factor()` prend désormais `(heure, mois)` et l'apprentissage long
  terme n'a lieu que sur les journées de ciel clair (résidu ≥ 0,80). Les scénarios
  d'apprentissage utilisent maintenant une journée claire (production = 90 % de la
  prévision) et un nouveau test vérifie qu'une journée nuageuse ne contamine pas le
  facteur structurel.

## 0.6.8

### Fixed
- **Sélecteur de date centré** : la barre de période et le sélecteur de date sont
  empilés et centrés sous les graphes ; le libellé de date se met à jour au clic
  sur « Maintenant ».

## 0.6.7

### Changed
- **Calibration solaire heure × mois (288 cellules)** : les facteurs de correction
  structurels passent de 24 valeurs (une par heure) à 24 × 12 = 288 (une par heure
  *et* par mois). Cela capture deux effets réels :
  - **Position du soleil** : à 51 °N, la hauteur solaire à 08 h est ~10° en décembre
    et ~35° en juin — un obstacle qui bloque le panel à faible angle n'impacte plus
    rien en été.
  - **Arbres à feuilles caduques** : un arbre au sud-est peut couper 60 % de la
    production en août (feuilles pleines) et n'avoir aucun effet en février.
  Migration automatique : les 24 anciens facteurs sont copiés sur les 12 mois comme
  point de départ, sans perte d'apprentissage existant.

## 0.6.6

### Changed
- **Refresh solaire de jour uniquement** : l'add-on calcule le lever et le coucher
  du soleil via une formule astronomique (lat/lon, sans librairie externe) et ne
  contacte Forecast.Solar que pendant la fenêtre diurne (±1 h de marge). L'intervalle
  passe de 6 h à 2 h pour être plus réactif aux changements météo — sans dépasser
  le quota de 12 appels/jour même en été (≤8 rafraîchissements sur 16 h de jour).
- **Calibration long terme sur ciel clair seulement** : le facteur de correction
  par heure (ombrage structurel des arbres, bâtiments) n'est mis à jour que
  lorsque le résidu météo du jour est ≥ 0,80. Sur les journées nuageuses, la
  production basse vient des nuages, pas de l'ombrage, et ne doit pas contaminer
  le signal d'apprentissage. La correction intra-journalière (météo du jour) reste
  active tous les jours quel que soit le temps.

## 0.6.5

### Changed
- **Couleurs EPEX sur référence historique fixe** : les barres du graphe et de la
  table de prix utilisent désormais un dégradé continu vert→jaune→rouge basé sur
  les **min/max jamais atteints** (mémorisés par zone), au lieu du min/max du jour
  affiché. Un créneau bon marché reste donc vert quel que soit le reste de la
  journée. Repli sur le min/max du jour tant que l'historique est insuffisant.
- **Prévision solaire plus fiable (correction météo intra-journalière)** : en plus
  du facteur de calibration par heure (biais systématique long terme), l'add-on
  compare en continu la production réelle du jour à ce qui était prévu pour les
  heures de jour déjà écoulées, et applique ce ratio (« météo du jour ») aux
  heures restantes. Un matin nuageux/ensoleillé reforme immédiatement la courbe
  du reste de la journée. Le facteur du jour est affiché sous « Prévisions 24h ».

## 0.6.4

### Changed
- **Sélecteur de date façon Home Assistant** sur les onglets **Consumption** et
  **Analysis** : barre avec icône calendrier (ouvre le sélecteur natif), bouton
  **Auj.** pour revenir à aujourd'hui, chevrons précédent/suivant et libellé de
  période centré (jour / mois / année selon l'agrégation choisie).

## 0.6.3

### Added
- **Stats de coût sur Consumption** : nouvelles cartes **Revenu**, **Dépenses** et
  **Total** (coût net en €) au-dessus des graphes, calculées sur la période
  sélectionnée (jour / mois / année). Le Total passe en vert quand il s'agit d'un
  crédit net (revenu > dépenses).

## 0.6.2

### Added
- **Comparatif Réel vs Prévisionnel** sur l'onglet **Analysis** : graphique
  combiné barres + lignes affichant le solaire et la consommation réels (kWh
  mesurés) avec, en superposition pointillée, les prévisions du plan 24h (quand
  la date sélectionnée est aujourd'hui).
- **Sélecteur de date** sur **Analysis** (boutons précédent/suivant + champ date)
  pour naviguer jour par jour, comme sur l'onglet Consumption.

### Changed
- **Add-on** : suppression de `ingress_port` (valeur par défaut 8099), passage au
  nouveau format `map` (`type: data` / `read_only`), et retrait des architectures
  dépréciées `armhf` et `armv7` (non supportées depuis Home Assistant 2025.12).

## 0.6.1

### Added
- **Énergie depuis de vrais capteurs (kWh)** : nouveaux réglages « Energy meters
  (kWh) » pour les compteurs réseau (import/export), solaire, maison et
  charge/décharge batterie. L'add-on lit les compteurs cumulatifs et calcule les
  deltas par intervalle (gestion des remises à zéro). Tout compteur laissé vide
  retombe sur l'intégration du capteur de puissance correspondant.
- **Récap en haut de Consumption** : totaux kWh **Réseau / Maison / Solaire /
  Batterie** sur la période choisie (jour / mois / année).

### Changed
- Le **prix en €** reste calculé par l'add-on à partir du tarif EPEX effectif
  (coût = kWh importés × tarif conso ; revenu = kWh exportés × tarif injection) —
  aucun capteur de prix requis.

## 0.6.0

### Changed
- **Refonte en 3 onglets** : **Live** (tout en kW — mode, mesures, flux, graphe de
  puissance), **Consumption** (kWh & € — graphes conso/coût + sélecteur de date),
  **Analysis** (EPEX, prévisions 24h, plan batterie).
- **Internationalisation (i18n)** : l'interface suit la langue configurée dans
  Home Assistant quand elle est disponible (anglais et français fournis, base
  anglaise par défaut, extensible). Détection via la langue du frontend HA.
- Le sélecteur Heure/Jour/Année est désormais sur l'onglet **Consumption**.

### À venir (étape 2)
- kWh & € mesurés depuis de vrais **capteurs d'énergie** HA configurables
  (réseau import/export, production, conso, **recharge VE**) au lieu d'être
  calculés par intégration de la puissance — corrige la conso « linéaire ».

## 0.5.33

### Changed
- **Planificateur — fin des charges réseau inutiles la nuit** : la charge depuis
  le réseau dans les créneaux les moins chers est désormais limitée au **déficit**
  d'énergie que la prévision solaire ne couvrira pas. Si le surplus solaire prévu
  de la journée suffit à remplir la batterie, aucune charge réseau n'est planifiée
  — inutile de payer le réseau la nuit quand le solaire gratuit arrive.

## 0.5.32

### Changed
- **Barre d'onglets** : fond blanc (couleur de carte du thème) sur toute la
  largeur. L'onglet actif est désormais en **gras et noir** (couleur de texte du
  thème) avec un soulignement noir, au lieu du bleu d'accent.

## 0.5.31

### Changed
- **Filtre d'historique global** (page Energy) : un seul contrôle
  Heure / Jour / Année + sélecteur de date (avec navigation ‹ ›) pilote
  maintenant les deux graphes Consommation et Coût, au lieu d'un réglage séparé
  par graphe.
  - **Heure** : 24 barres horaires du jour choisi
  - **Jour** : barres journalières du mois choisi
  - **Année** : barres mensuelles de l'année choisie
- L'API `/api/energy/history` accepte un paramètre `date` qui ancre
  l'agrégation sur la période demandée.

## 0.5.30

### Changed
- **Graphes au thème Home Assistant** : les couleurs (texte des axes, légendes,
  grilles) sont désormais reprises des variables de thème HA via les valeurs par
  défaut de Chart.js, au lieu de gris codés en dur. Les graphes s'adaptent au
  mode clair/sombre et aux thèmes personnalisés.

## 0.5.29

### Changed
- **Onglets style Home Assistant** : barre d'onglets soulignés (onglet actif en
  couleur d'accent), cartes aux coins arrondis avec ombre légère pour coller au
  thème HA.
- **URL par onglet** : la page active est mémorisée dans l'URL
  (`#energy` / `#analyse` / `#settings`) — un rafraîchissement reste sur le même
  onglet, et les boutons précédent/suivant du navigateur fonctionnent.
- **Graphes Consommation / Coût** agrandis (même hauteur que le graphe de
  puissance au-dessus).

## 0.5.28

### Added
- **Graphe de prévisions 24h** (onglet Analyse) : production solaire prévue +
  consommation prévue.
- **Apprentissage solaire** : un facteur de correction par heure est appris en
  comparant la production réelle à la prévision Forecast.Solar, puis appliqué aux
  prévisions futures — l'estimation s'adapte progressivement à l'ombrage, à
  l'orientation et à la salissure propres à l'installation. Persisté dans `/data`,
  facteur moyen affiché dans l'onglet Analyse.

### Notes
- La consommation était déjà adaptative (moyenne glissante par heure-de-semaine
  sur 7 jours, persistée depuis 0.5.25).

## 0.5.27

### Changed
- **Refonte des onglets** : l'onglet *Dashboard* est supprimé et fusionné dans
  **Energy** (mode + relevés en direct + décisions + flux + graphe de puissance
  + Consommation/Coût). Nouvel onglet **Analyse** regroupant les prix EPEX et le
  plan batterie 24h.
- **Graphe Consommation** : barres empilées (autoconsommation solaire + import)
  au-dessus de l'axe, export en négatif en dessous ; empilement vertical sur
  écran étroit (responsive).
- **Graphe Prix payé** : coût affiché en négatif sous le revenu (couleurs
  conservées — revenu vert, coût rouge).

## 0.5.26

### Fixed
- **Forecast.Solar rate-limit**: la prévision solaire est désormais mise en cache
  et rafraîchie au maximum toutes les 6 h (au lieu de chaque reconstruction du
  plan, toutes les 30 min). Évite les erreurs 429 du tier gratuit. La dernière
  prévision valide est conservée en cas d'échec. Le cache est invalidé quand les
  réglages panneaux/localisation changent.

### Added
- Suite de tests **pytest** (optimizer, scheduler, parsing EPEX, energy_log,
  historique de consommation).
- **Intégration continue GitHub Actions** : exécution des tests + lint d'add-on
  Home Assistant à chaque push / pull request.

## 0.5.25

### Added
- **Plan batterie 24h** affiché dans l'onglet Energy (exploite enfin l'endpoint
  `/api/forecast`) : action prévue, kW, prix d'achat et raison par heure, avec
  surlignage de l'heure courante.

### Fixed
- **Fuseau horaire** : conversion correcte heure locale → UTC dans le mapping
  des prix EPEX du planificateur. Corrige un décalage d'1–2 h qui désalignait
  prix et créneaux.
- **Persistance de l'historique de consommation** entre redémarrages
  (`/data/consumption_history.json`).
- **Écritures disque du journal d'énergie** limitées (throttle 5 min) avec un
  flush garanti à l'arrêt, au lieu d'une réécriture à chaque tick.
- Redémarrage propre de la boucle d'optimisation après modification de
  l'intervalle de mise à jour (`_loop_task` correctement réassignée).
- La zone EPEX active est maintenant exposée par `/api/epex` (affichage de la
  zone dans le dashboard).
