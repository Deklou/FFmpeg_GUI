# FFmpeg GUI

Logiciel Windows pour convertir des vidéos MP4 et MKV avec FFmpeg.

Il permet de convertir plusieurs vidéos à la fois, de choisir entre H.264 et H.265, de régler la qualité et de suivre la progression. On peut aussi glisser-déposer des fichiers ou des dossiers dans la fenêtre.

## Télécharger

Récupérer `FFmpeg_GUI.exe` dans les [Releases](https://github.com/Deklou/FFmpeg_GUI/releases).

FFmpeg reste nécessaire : [télécharger FFmpeg](https://ffmpeg.org/download.html), puis sélectionner `ffmpeg.exe` dans le logiciel (dans le dossier `bin` du téléchargement).

## Lancer depuis le code source

```powershell
python -m pip install -r requirements.txt
python main.py
```

## Choisir le mode de contrôle vidéo

Dans les réglages avancés, le champ **Mode** permet de choisir (H.264 ou H.265) :

- **Qualité constante (CRF)** : réglage historique ; la taille finale varie.
- **Bitrate vidéo cible** : débit moyen souhaité en kb/s, hors audio (par piste vidéo).
- **Taille de fichier cible** : taille totale approximative en Mo (1 Mo = 1 048 576 octets), pour chaque fichier du lot, pas pour l'ensemble du lot. FFmpeg encode en deux passes ; le calcul réserve la place des pistes audio/sous-titres conservées et 2 % pour le conteneur. Le résultat peut différer de la cible, notamment sur les vidéos courtes, les pistes audio réencodées ou les contenus peu complexes. Ce n'est pas une limite maximale garantie.

Ce dernier mode nécessite une seule piste vidéo par fichier et `ffprobe.exe` (fourni dans le dossier `bin` de FFmpeg, à côté de `ffmpeg.exe`, ou dans le PATH). Une cible inférieure au budget nécessaire aux pistes conservées est signalée comme une erreur, sans changer automatiquement les réglages des pistes.

Les presets enregistrent aussi le mode et les valeurs cibles ; les anciens presets restent en mode CRF. Les sorties existantes ne sont jamais écrasées sans confirmation.

## Si une sortie existe déjà

Au lancement d'un lot (vidéo ou audio), une fenêtre indique le chemin de chaque destination existante :

- **Renommer** (choix par défaut) : conserver les deux fichiers, avec un nom disponible tel que `video (2).mkv`, `video (3).mkv`, etc. La colonne Destination est mise à jour.
- **Remplacer** : conserver l'ancienne sortie jusqu'à ce que le nouvel encodage ait réussi. Si le fichier précédent a été modifié entre-temps, le remplacement est refusé.
- **Ignorer** : garder la sortie existante et passer au fichier suivant.
- **Annuler** : ne lancer aucun traitement du lot.

La case « Appliquer à tous les conflits de ce lot » évite de répéter le choix. Elle ne s'applique pas aux lots futurs. Les vidéos sources ne peuvent jamais être remplacées.
