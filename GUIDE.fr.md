# Utiliser O2M

*[In English](GUIDE.md)*

O2M est installé et la page s'ouvre : ce guide prend la suite. Pour l'installer, voir
[INSTALL.md](INSTALL.md) (en anglais). L'interface est en anglais : ses mots sont donnés
ici *en italique*.

- [Cinq minutes pour commencer](#cinq-minutes-pour-commencer)
- [Votre première box](#votre-première-box)
- [Les deux molettes](#les-deux-molettes)
- [Pourquoi ce titre ?](#pourquoi-ce-titre-)
- [Apprendre vos goûts à O2M](#apprendre-vos-goûts-à-o2m)
- [Les états d'un titre](#les-états-dun-titre)
- [Les lignes intelligentes](#les-lignes-intelligentes)
- [Des box qui suivent la journée](#des-box-qui-suivent-la-journée)
- [Podcasts, infos et radio](#podcasts-infos-et-radio)
- [D'où sort le son](#doù-sort-le-son)
- [Les objets](#les-objets)
- [Ce qui sort de votre serveur](#ce-qui-sort-de-votre-serveur)
- [Avec un groupe, une classe, une étude](#avec-un-groupe-une-classe-une-étude)

## Cinq minutes pour commencer

Une **box** est quelque chose qu'on allume : un album, quelques playlists, une radio, un
podcast, ou une règle comme « ce que j'écoute d'habitude à cette heure ». Allumez-en
plusieurs : elles alimentent **une seule file**.

La page a deux vues du même moteur :

| Vue | Adresse | Pour |
|---|---|---|
| ***Basic*** | `/basic` | quatre interrupteurs (*Music, Podcast, Info, Radio*), un bouton ***All***, deux molettes |
| ***Full*** | `/mood` | toutes les box, la carte des humeurs, la file, le détail de chaque titre |

Dans la vue *Full* :

- **un appui sur une box** l'allume, un autre l'éteint et retire ses titres ;
- **l'œil** d'une box ouvre sa page ;
- **un appui sur un titre** ouvre ses détails, **deux** le jouent tout de suite, un **appui
  long** le soulève pour le déplacer ;
- les petits onglets au-dessus des box montrent vos albums, artistes, étiquettes et chaînes,
  qui s'allument comme des box. Le **dé** en choisit un au hasard.

Sur un téléphone, une section s'affiche à la fois : touchez son titre pour en changer.

## Votre première box

1. Ouvrez les **détails** d'un titre et touchez le cadenas : *Enable editing*. O2M demande de
   se connecter avec Spotify, sauf s'il a été installé avec `edit_open`.
2. Au bout des box, touchez ***New box***, puis ***Guided***.
3. Choisissez un genre de box : *Music, Podcasts, Info* ou *Radio*. Donnez-lui un nom.
4. Ajoutez du contenu : parcourez vos playlists et vos albums (*Browse*), cherchez
   (*Search*), ou prenez une règle toute faite (*Smart patterns*).
5. Gardez l'ordre *Smart shuffled*, puis ***Create box***.

De bonnes premières box :

| Box | Contenu |
|---|---|
| Tous les jours | la règle *Auto mix* |
| Matin | *News flash (scheduled)*, et votre radio |
| À finir | *Unfinished podcasts* |
| Un artiste, un label, une ambiance | quelques albums et playlists |

Une box ajoute à peu près autant d'éléments que l'indique son *Max tracks*, partagés à égalité
entre ses lignes : trois playlists dans une box de 30 donnent environ dix titres chacune.

## Les deux molettes

***Discovery***, de *focused* (0) à *crazy* (10), règle jusqu'où O2M s'éloigne de ce que vous
connaissez. Voici où puise l'*Auto mix* :

| Source | 0 | 5 | 10 |
|---|---|---|---|
| Vos favoris | 33 % | 20 % | 7 % |
| Ce que vous écoutez d'habitude à cette heure | 27 % | 22 % | 17 % |
| Vos playlists | 27 % | 22 % | 17 % |
| Vos albums et artistes enregistrés | 13 % | 15 % | 17 % |
| Promus récemment, à trier | 0 % | 5 % | 10 % |
| Nouveau pour vous | 0 % | 17 % | 33 % |

***Mood*** dit l'humeur voulue : *intense, calm, normy, happy, energetic*. La vue *Full* la
sépare en deux, l'énergie (***Energy***) et l'ambiance, sombre ou claire (***Ambiance***). Plus
*Discovery* est haut, plus O2M cherche loin autour de l'humeur demandée.

Un nouveau réglage s'applique aux box qui en dépendent, dès le titre suivant. Le titre en
cours n'est jamais coupé. Quand une box impose sa propre humeur, un anneau fin dans la
molette le montre.

## Pourquoi ce titre ?

La plupart des plateformes ne répondent pas à cette question. Dans O2M, ouvrez les détails du
titre :

| Ligne | Ce qu'elle dit |
|---|---|
| ***Source*** | la box ou la source qui l'a amené |
| ***Status*** | sa place dans votre bibliothèque ([les états](#les-états-dun-titre)) |
| ***Popularity*** | sa note, sur 10, calculée sur *vos* écoutes seulement |
| ***Plays***, ***Last played*** | les faits derrière la note |
| ***Energy***, ***Valence***, ***Mood*** | ce qui l'a rapproché de l'humeur demandée |

### La popularité

La note est une formule que tout le monde peut lire, dans
[popularity.py](o2m/o2m_core/popularity.py) :

| Ce que vous faites | Ce que fait la note |
|---|---|
| rien encore | elle part d'environ 3,5 sur 10 : ni bonne ni mauvaise |
| finir le titre | elle monte, beaucoup la première fois, puis de moins en moins. L'écouter jusqu'au bout compte pour environ deux tiers, l'écouter souvent pour un tiers |
| le passer | elle baisse. Passé à chaque fois, il en perd la moitié |
| toucher le cœur | + 1 |
| le garder dans plusieurs playlists | jusqu'à + 1 |
| le découvrir | un petit bonus, qui s'efface dans les semaines qui suivent |
| le rejeter (cœur barré) | 0 |

**Elle ne s'use pas.** Un titre que vous avez aimé et pas entendu depuis un an garde sa note.

### Le temps

Ce qui bouge avec le calendrier, c'est le repos. Un titre que vous venez d'entendre a vingt
fois moins de chances d'être tiré, puis il les retrouve peu à peu : cinq jours, jusqu'à dix
pour ceux que vous écoutez le plus. O2M compte aussi combien d'autres musiques sont passées
depuis, et garde le plus strict des deux.

### Les deux ensemble

La chance d'un titre, c'est sa popularité, multipliée par son repos, multipliée par sa
proximité avec l'humeur demandée. Avec *Discovery* à 0, la note pèse lourd. À 10, elle ne
compte plus. Le repos compte toujours.

### Toute la file

Le **tableau de bord de la file**, en tête de la section *Mood*, montre la même chose pour
toute la file : la part de nouveautés, d'où elles viennent, ce que vous n'avez jamais écouté.
Pendant un remplissage, il montre combien de titres ont été examinés et combien ont été
gardés.

**Ce qui est moins sûr.** L'humeur d'un titre est mesurée le plus souvent par un service
extérieur. Comparée à 349 titres réglés à la main, son énergie tombait du bon côté 79 fois
sur 100, mais le clair ou sombre seulement 62 fois, à peine mieux que de répondre toujours la
même chose. Corrigez dans les détails une humeur qui sonne faux : O2M n'écrase jamais ce que
vous avez réglé.

## Apprendre vos goûts à O2M

Vous le lui apprenez surtout en écoutant.

| Ce que vous faites | Ce qu'O2M en conclut |
|---|---|
| écouter un nouveau titre jusqu'au bout, 2 à 5 fois (moins quand *Discovery* est haut) | il passe dans ***incoming***, une playlist que vous triez ([une option](#les-états-dun-titre)) |
| passer un titre | sa note baisse un peu. Une seule fois ne le condamne jamais |
| passer deux fois un titre d'*incoming*, et au moins une fois pour deux écoutes complètes | il part à la corbeille (*trash*) |
| passer trois fois un titre de la bibliothèque, et deux fois plus souvent que vous ne le finissez | il quitte la playlist d'où il venait. Jamais un favori |
| toucher le **cœur** | favori : il revient plus souvent |
| toucher le **cœur barré** | il quitte la file et n'est plus tiré. Touchez encore pour changer d'avis |

Ce que vous demandez par son nom (*Play now*, *Play next*) est toujours joué.

## Les états d'un titre

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/schemas/life-fr-dark.png">
  <img alt="La vie d'un titre sur 90 jours : sa popularité, sa chance d'être tiré, et ses états, new, incoming, library, favorites." src="docs/schemas/life-fr-light.png">
</picture>

La ligne *Status* d'un titre dit où il en est avec vous.

| État | Ce qu'il veut dire | Comment un titre y arrive |
|---|---|---|
| ***new*** (nouveau) | nouveau pour vous, ou presque | par défaut |
| ***incoming*** (à trier) | il vous a assez plu : il attend dans une playlist que vous le rangiez | après assez d'écoutes complètes : 5 avec *Discovery* à 0, 4 de 1 à 4, 3 de 5 à 8, 2 à partir de 9 |
| ***library*** (bibliothèque) | il fait partie de votre fonds | vous le rangez dans une playlist que joue une de vos box ; l'état change à la prochaine écoute depuis celle-ci |
| ***favorites*** (favori) | ce que vous aimez | vous touchez le cœur ; l'état change à la prochaine écoute comme favori |
| ***trash*** (corbeille) | il n'est plus tiré | passé au moins deux fois pendant qu'il était à trier, et au moins une fois pour deux écoutes complètes |
| ***hidden*** (à part) | mis de côté : la musique des enfants, une playlist de fête | joué depuis une box de type *hidden*. Il ne revient que si vous allumez une telle box |

Les podcasts et les infos ont leurs propres états, *podcast* et *info* : ils s'écoutent une
fois, sans note ni repos.

**Deux de ces passages sont une option.** Aller dans *incoming* et aller à la corbeille écrivent
dans vos playlists Spotify : il leur faut donc deux choses. D'abord le réglage :
`O2M_OPTION_AUTOFILL_PLAYLISTS` dans `.env` avec Docker, où le fichier d'exemple l'allume ;
`option_autofill_playlists` dans `o2m.conf` ailleurs, où il est éteint au départ. Ensuite une box
de type *incoming* et une de type *trash*, chacune avec une de vos playlists Spotify. Sans elles,
un titre reste *new*, et sa note suit quand même vos écoutes.

## Les lignes intelligentes

Une ligne d'une box peut nommer un album ou une radio. Elle peut aussi poser une question à
votre historique : la réponse change avec vos écoutes. Dans l'éditeur de box, elles sont sous
***Smart pattern***.

| Dans l'éditeur | Ligne | Ce qu'elle joue |
|---|---|---|
| *Auto mix* | `auto:library` | le mélange complet : favoris, habitudes, playlists, albums, titres à trier et nouveautés, dosés par *Discovery* |
| *Usual tracks for this hour* | `now:library` | ce que vous finissez d'habitude à cette heure. *Discovery* élargit la fenêtre, jusqu'à cinq heures de chaque côté |
| *Daily habits* | `herenow:library` | pour moitié la ligne précédente, pour moitié vos albums enregistrés |
| *O2M favorites* | `o2m:favorites` | un tirage parmi les titres qui ont un cœur |
| *New, not finished yet* | `newnotcompleted:library` | les nouveautés que vous avez finies au moins une fois, et jamais passées |
| *Recent additions* | `newrecent:library` | les titres de vos albums enregistrés et de vos favoris que vous n'avez jamais écoutés |
| *Random saved album / artist* | `albums:spotify` | un album que vous avez enregistré, dans l'ordre, ou un artiste que vous suivez |
| *Unfinished podcasts* | `podcasts:unfinished` | les longs épisodes et les vidéos commencés, le plus récent d'abord |
| *News flash (scheduled)* | `infos:library` | le dernier journal de France Inter ou de France Culture, ou rien si vous l'avez entendu |
| *All podcast / info / radio sources* | `meta_podcasts`, `meta_infos`, `meta_radios` | ce genre de source, dans toutes vos box |
| *Everything* | `meta_all` | seule dans une box, le bouton **All** sous forme d'objet |

`tag:jazz` joue tous vos titres qui portent ce tag, et `rf:sujet:climat` les épisodes de Radio
France sur un sujet.

## Des box qui suivent la journée

Une ligne d'une box peut ne valoir qu'à certaines heures. Sur la page de la box, passez le
contenu en ***Raw*** :

```
#Matin
07:00-09:00 > infos:library
#Soir
19:00-23:30 > {
  mood:calm
  dl:2
  auto:library
}
```

- `#` avant une ligne lui donne un nom. `#` devant une ligne l'éteint.
- `mood:calm` et `dl:2` (*Discovery*) sont des réglages : ils l'emportent sur les molettes
  jusqu'à ce que vous y touchiez.
- `box:` suivi de l'identifiant d'une box inclut toute cette box dans celle-ci.

*Line syntax*, sous le contenu, rappelle tout cela. La liste complète est dans
[CLAUDE.md](CLAUDE.md#box-data-the-complete-line-reference) (en anglais).

## Podcasts, infos et radio

- Un épisode **reprend où vous l'avez laissé**. Terminé, il ne revient pas de lui-même.
- *News flash* joue le dernier journal ou rien, jamais celui de la veille.
- La page d'une chaîne propose ***Skip intro*** (la publicité du début) et ***Volume boost***.
  Une radio a une durée limite, ***Play limit***, après laquelle O2M passe à la suite.
- Collez l'adresse d'une page web dans la recherche : O2M liste ce qui peut y être écouté. Cela
  ne marche pas avec tous les sites.

## D'où sort le son

| | |
|---|---|
| **Du serveur ou du Pi** | votre téléphone n'est qu'une télécommande. Plusieurs téléphones peuvent la partager |
| **De cet appareil** | le bouton casque fait du téléphone ou de l'ordinateur une enceinte, en phase avec les autres. Il est là quand O2M a été installé avec Snapcast |
| **Hors ligne** | le bouton nuage. Premier appui : la file se télécharge, le serveur continue de jouer. Deuxième : cet appareil joue ses propres fichiers, avec ou sans réseau. Troisième : retour au serveur |

Hors ligne, ce que vous écoutez est gardé, puis envoyé au serveur à son retour. Dans *Settings →
Listening*, choisissez la place accordée aux téléchargements, et activez *Box subscriptions*
pour garder des box prêtes. Rouvrir la page sans réseau demande qu'O2M soit servi en HTTPS.

## Les objets

Une carte, une figurine ou une pochette de disque munie d'un tag NFC joue sa box quand on la
pose, et l'arrête quand on la retire. Il faut un
[lecteur](INSTALL-PI.md#objects-the-nfc-reader), ou
[Home Assistant et votre téléphone](homeassistant/README.md#ideas).

**Relier un nouveau tag à une box ne se fait pas encore depuis la page.** Créez la box, puis
écrivez l'identifiant du tag dans la base. Une application NFC sur téléphone l'affiche : enlevez
les deux-points, gardez les majuscules.

```sql
UPDATE box SET uid = '04A31B7C925E80' WHERE description = 'Dimanche matin';
```

Faites-le avant d'inclure cette box dans une autre, qui la désigne par cet identifiant.

## Ce qui sort de votre serveur

Votre historique d'écoute (quoi, quand, jusqu'où) et vos box sont dans une base de données sur
votre serveur. Personne d'autre ne les garde pour vous : sauvegardez-la.

Pour fonctionner, O2M interroge d'autres services :

| Qui | Ce qu'il reçoit |
|---|---|
| Spotify, si vous l'utilisez | ce qu'il joue pour vous (il en garde son propre historique), vos favoris et les playlists qu'O2M modifie |
| ReccoBeats | les identifiants Spotify des titres, pour mesurer leur humeur |
| ListenBrainz, Wikidata | des artistes, des titres ou leurs identifiants, pour les genres et les artistes proches |
| LRCLIB, lyrics.ovh | le titre et l'artiste en cours, pour les paroles |
| Radios, hébergeurs de podcasts, YouTube | la demande de ce que vous écoutez chez eux |

O2M ne dit à aucun d'eux qui vous êtes, sauf à Spotify où vous êtes connecté. Mais chacun voit
l'adresse internet de votre serveur, comme n'importe quel site. *Copy public link*, dans vos
épisodes favoris, publie cette liste à qui a le lien. *New link* annule l'ancien.

## Avec un groupe, une classe, une étude

O2M repose sur des règles ouvertes et ses propres données : il peut servir à montrer ce qu'est
une recommandation. Trois choses à essayer :

1. **Tourner une seule molette.** Allumez *Auto mix* avec *Discovery* à 0, regardez le tableau
   de bord de la file, puis recommencez à 10. Même bibliothèque, même personne : qu'est-ce qui a
   changé, et qui l'a décidé ?
2. **Suivre un titre.** Notez sa popularité, écoutez-le jusqu'au bout, passez-le un autre jour,
   et regardez de nouveau. La formule explique chaque étape.
3. **Prendre le moteur en défaut.** Cherchez dix titres dont l'humeur vous semble fausse et
   comparez avec votre voisin. Est-ce une erreur, ou une affaire de goût ?

À savoir avant :

- **Une installation a un seul historique.** Tous ceux qui l'utilisent nourrissent les mêmes
  notes : O2M ne distingue pas les personnes. Pour des profils séparés, installez-le plusieurs
  fois.
- **Qui atteint la page commande la musique.** Il n'y a pas de mot de passe, seule la
  modification est protégée. Dans un lieu public, voir
  [INSTALL.md](INSTALL.md#before-you-open-it-to-the-internet).
- Les sources libres (vos fichiers, les radios, les podcasts) suffisent. Un compte Spotify
  personnel n'est pas prévu pour diffuser de la musique en public.
- La page *Stats* montre l'historique. Les données brutes sont dans la base, tables `track` et
  `stats_raw`. Si d'autres personnes utilisent votre O2M, dites-leur que leurs écoutes sont
  enregistrées.
