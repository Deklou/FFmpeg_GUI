"""Découverte, planification des destinations, glisser-déposer et renommages."""
import os
import hashlib
import shutil
import errno
from collections import Counter
from pathlib import Path
VIDEO_EXTENSIONS = {'.mkv', '.mp4'}

def path_identity(path):
    return os.path.normcase(os.path.abspath(str(path))).casefold()

def is_within(path, folder):
    try:
        Path(path).resolve().relative_to(Path(folder).resolve())
        return True
    except ValueError:
        return False

def discover_videos(folder, recursive=False, exclude_folder=None):
    """Fichiers vidéos trouvés ; les sorties éventuellement imbriquées sont exclues."""
    root = Path(folder)
    excluded = Path(exclude_folder) if exclude_folder and is_within(exclude_folder, root) and (Path(exclude_folder).resolve() != root.resolve()) else None
    iterator = root.rglob('*') if recursive else root.iterdir()
    return sorted((str(p) for p in iterator if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and (excluded is None or not is_within(p, excluded))), key=str.casefold)

def plan_destinations(sources, roots, output_folder, extension, preserve_tree=True):
    """Renvoie des chemins de sortie pour chaque source, sans collision de lot.

    roots associe l'identité d'un fichier à son dossier racine d'import,
    ou None si le fichier a été ajouté individuellement.
    """
    output = Path(output_folder)
    proposals = []
    for source in sources:
        source_path = Path(source)
        relative_dir = Path()
        root = roots.get(path_identity(source))
        if preserve_tree and root:
            try:
                relative_dir = source_path.parent.resolve().relative_to(Path(root).resolve())
            except ValueError:
                relative_dir = Path()
        proposals.append(output / relative_dir / (source_path.stem + '.' + extension))
    keys = [path_identity(p) for p in proposals]
    duplicates = Counter(keys)
    destinations = []
    used = set()
    for source, proposal, key in zip(sources, proposals, keys):
        target = proposal
        if duplicates[key] > 1 or key in used:
            digest = hashlib.sha256(path_identity(source).encode('utf-8')).hexdigest()[:10]
            target = proposal.with_name(f'{proposal.stem}__{digest}{proposal.suffix}')
        candidate_key = path_identity(target)
        attempt = 2
        while candidate_key in used:
            target = proposal.with_name(f'{proposal.stem}__{digest}_{attempt}{proposal.suffix}')
            candidate_key = path_identity(target)
            attempt += 1
        used.add(candidate_key)
        destinations.append(target)
    return destinations


def classify_paths(paths):
    """Sépare vidéos et dossiers existants, sans doublons et sans scanner.

    Les fichiers contenus dans les dossiers seront ensuite gérés par le
    système de surveillance existant (et l'option 'sous-dossiers').
    """
    videos, folders = ([], [])
    seen = set()
    for value in paths:
        path = Path(value)
        try:
            if not path.exists():
                continue
            identity = str(path.resolve()).casefold()
            if identity in seen:
                continue
            if path.is_dir():
                folders.append(str(path))
                seen.add(identity)
            elif path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                videos.append(str(path))
                seen.add(identity)
        except OSError:
            continue
    return (videos, folders)


def file_signature(path):
    """Signature de fichier, ou None si l'OS n'offre pas d'ID fiable.

    st_dev/st_ino identifient l'objet fichier sur un volume local. La taille et
    le mtime limitent le risque de confusion lors d'une suppression/recréation.
    """
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    if not getattr(stat, 'st_ino', 0):
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)

def renamed_candidate(old_path, signature, occupied_paths=()):
    """Renvoie le nouveau chemin seulement si la correspondance est unique.

    Ne cherche que dans le dossier d'origine et ne traverse pas ses sous-dossiers.
    Cela protège contre la réassociation à un autre fichier homonyme ou semblable.
    """
    if signature is None or Path(old_path).exists():
        return None
    parent = Path(old_path).parent
    occupied = {str(Path(p).resolve()).casefold() for p in occupied_paths}
    matches = []
    try:
        for candidate in parent.iterdir():
            if candidate.suffix.lower() in VIDEO_EXTENSIONS and candidate.is_file() and (str(candidate.resolve()).casefold() not in occupied) and (file_signature(candidate) == signature):
                matches.append(candidate)
                if len(matches) > 1:
                    return None
    except OSError:
        return None
    return str(matches[0]) if len(matches) == 1 else None


def output_change_requires_rescan(previous_output, new_output, monitored_roots):
    """Rescanner seulement si les exclusions des dossiers surveillés changent.

    Un dossier de sortie est exclu de la découverte uniquement lorsqu'il
    est un sous-dossier STRICT d'une racine surveillée.
    """
    def excluded_for(root, output):
        if not output:
            return None
        try:
            root_resolved = Path(root).resolve()
            output_resolved = Path(output).resolve()
            output_resolved.relative_to(root_resolved)
        except (ValueError, OSError):
            return None
        if output_resolved == root_resolved:
            return None
        return path_identity(output_resolved)

    return any(
        excluded_for(root, previous_output) != excluded_for(root, new_output)
        for root in monitored_roots
    )


def publish_without_overwrite(temporary, target):
    """Publie une conversion sans remplacer une sortie créée entre-temps.

    La création de lien est atomique sur les volumes qui la supportent. Sur
    d'autres systèmes de fichiers, l'ouverture exclusive évite l'écrasement.
    Retourne False si la destination existe déjà.
    """
    temporary, target = Path(temporary), Path(target)
    try:
        os.link(temporary, target)
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EACCES, errno.ENOSYS,
                             errno.EXDEV, errno.EOPNOTSUPP, errno.ENOTSUP}:
            raise
        created_identity = None
        try:
            with target.open('xb') as destination:
                info = os.fstat(destination.fileno())
                if info.st_ino:
                    created_identity = (info.st_dev, info.st_ino)
                with temporary.open('rb') as source:
                    shutil.copyfileobj(source, destination, length=1024 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
        except FileExistsError:
            return False
        except OSError:
            # Ne jamais supprimer une destination qui n'a pas été créée par
            # cet appel ou qui a été remplacée entre-temps.
            if created_identity is not None:
                try:
                    info = target.lstat()
                    if (info.st_dev, info.st_ino) == created_identity:
                        target.unlink()
                except OSError:
                    pass
            raise
    temporary.unlink()
    return True


def destination_identity(path):
    """Identité physique du chemin, y compris les dossiers symboliques."""
    try:
        return path_identity(Path(path).resolve())
    except (OSError, RuntimeError):
        return path_identity(path)


def source_identities(sources):
    """Index des chemins et des objets source pour protéger tout le lot."""
    paths, files = set(), set()
    for source in sources:
        paths.update((path_identity(source), destination_identity(source)))
        try:
            info = Path(source).stat()
        except OSError:
            continue
        if info.st_ino:
            files.add((info.st_dev, info.st_ino))
    return paths, files


def _matches_source(target, identities):
    paths, files = identities
    if path_identity(target) in paths or destination_identity(target) in paths:
        return True
    try:
        info = Path(target).stat()
    except OSError:
        return False
    return (info.st_dev, info.st_ino) in files


def destination_is_source(target, sources):
    """Ne jamais autoriser une sortie qui désigne un fichier source."""
    return _matches_source(target, source_identities(sources))


def replacement_signature(path):
    """Autorise uniquement un fichier normal, et identifie sa version.

    Ne suit pas les liens symboliques. Un fichier inaccessible ou un système
    sans identité fiable ne peut pas faire l'objet d'un remplacement autorisé.
    """
    import stat
    try:
        info = Path(path).lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def next_output_name(base, reserved):
    """Choisit le premier suffixe libre (2), (3)... sans toucher au disque."""
    base = Path(base)
    number = 2
    while True:
        candidate = base.with_name(f'{base.stem} ({number}){base.suffix}')
        if (not os.path.lexists(candidate) and path_identity(candidate) not in reserved
                and destination_identity(candidate) not in reserved):
            return candidate
        number += 1


def resolve_output_conflicts(targets, canonical_targets, sources, ask):
    """Planifie le lot avant tout encodage, sans créer ni supprimer de fichier.

    ask(target, alternative, can_replace) -> (action, apply_all).
    Retourne (destinations, signatures de remplacement, indices ignorés), ou
    None en cas d'annulation. Le choix global est local à cet appel.
    """
    targets = [Path(target) for target in targets]
    canonical_targets = [Path(target) for target in canonical_targets]
    sources = list(sources)
    if not len(targets) == len(canonical_targets) == len(sources):
        raise ValueError('Les sources et destinations doivent correspondre.')
    reserved = {key for path in [*targets, *canonical_targets, *sources]
                for key in (path_identity(path), destination_identity(path))}
    if len({destination_identity(p) for p in targets}) != len(targets):
        raise ValueError('Plusieurs destinations correspondent au même fichier.')
    identities = source_identities(sources)
    if any(_matches_source(target, identities) for target in targets):
        raise ValueError('Une destination correspond à une vidéo source du lot. Choisis un autre dossier de sortie.')
    replacements = {}
    ignored = set()
    default_action = None
    for index, target in enumerate(targets):
        if not os.path.lexists(target):
            continue
        signature = replacement_signature(target)
        alternative = next_output_name(canonical_targets[index], reserved)
        if default_action is None or (default_action == 'replace' and signature is None):
            action, apply_all = ask(target, alternative, signature is not None)
        else:
            action, apply_all = default_action, False
        if action == 'cancel':
            return None
        if action == 'replace':
            if signature is None:
                raise ValueError(f'Impossible de remplacer en sécurité : {target}')
            replacements[index] = signature
        elif action == 'rename':
            # Vérifier de nouveau, notamment après le temps passé dans le dialogue.
            alternative = next_output_name(canonical_targets[index], reserved)
            targets[index] = alternative
            reserved.update((path_identity(alternative), destination_identity(alternative)))
        elif action == 'skip':
            ignored.add(index)
        else:
            raise ValueError('Choix de sortie non reconnu.')
        if apply_all:
            default_action = action
    return targets, replacements, ignored


def publish_conversion(temporary, target, expected_signature=None, sources=()):
    """Publie après réussite, sans écrasement implicite.

    Le remplacement utilise le fichier temporaire du même dossier : l'ancien
    reste intact jusqu'au renommage final. Si la sortie a changé depuis
    l'autorisation, le remplacement est refusé.
    """
    if destination_is_source(target, sources):
        raise ValueError('La destination correspond à un fichier source.')
    if expected_signature is None:
        return publish_without_overwrite(temporary, target)
    if replacement_signature(target) != expected_signature:
        raise ValueError('La sortie à remplacer a été modifiée ou supprimée depuis la confirmation.')
    os.replace(temporary, target)
    return True
