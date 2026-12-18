"""Calcul du budget vidéo en mode taille cible, sans dépendance Qt."""
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

# Comme les tailles déjà affichées dans l'interface : 1 Mo = 1024² octets.
BYTES_PER_MIB = 1024 ** 2
AAC_KBPS = 192
CONTAINER_RESERVE = 0.02


def locate_ffprobe(ffmpeg_path):
    ffmpeg = Path(ffmpeg_path)
    probe = ffmpeg.with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
    return str(probe.resolve()) if probe.is_file() else shutil.which('ffprobe') or ''


def calculate_video_bitrate(target_size_mib, duration, *, copied_bytes=0, aac_tracks=0):
    """Budget pour une piste vidéo, en kb/s décimaux (arrondi inférieur)."""
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('Durée vidéo inconnue ou invalide : taille cible impossible.')
    available = target_size_mib * BYTES_PER_MIB * (1 - CONTAINER_RESERVE)
    available -= copied_bytes + aac_tracks * AAC_KBPS * 1000 / 8 * duration
    bitrate = math.floor(available * 8 / (duration * 1000))
    if bitrate < 1:
        raise ValueError(
            'Taille cible trop faible pour cette durée et les pistes conservées. '
            'Augmente la taille cible ou réduis/supprime les pistes audio ou sous-titres.'
        )
    return bitrate


def _probe(probe, source, args, cancel_event=None, timeout=120):
    """Interroge ffprobe hors du thread UI, avec délai maximal et annulation."""
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError('Analyse annulée.')
    command = [probe, '-v', 'error', *args, str(source)]
    try:
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors='replace',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        ) as process:
            deadline = time.monotonic() + timeout
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError('Analyse annulée.')
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError('Analyse ffprobe trop longue.')
                    try:
                        output, error = process.communicate(timeout=min(0.25, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
            if process.returncode != 0:
                raise ValueError(f'Analyse ffprobe impossible : {error.strip() or "erreur inconnue"}')
            return output
    except InterruptedError:
        raise
    except OSError as exc:
        raise ValueError(f'Impossible de lancer ffprobe : {exc}') from exc


def _copied_packet_bytes(probe, source, stream_type, cancel_event):
    # Le bitrate déclaré n'est pas toujours disponible en MKV ou en VBR.
    # Les tailles réelles des paquets permettent de budgéter aussi ces pistes.
    output = _probe(probe, source, [
        '-select_streams', stream_type, '-show_packets',
        '-show_entries', 'packet=size:packet_side_data=', '-of', 'compact=p=0:nk=0',
    ], cancel_event)
    try:
        return sum(int(line.split('|', 1)[0].removeprefix('size='))
                   for line in output.splitlines() if line.startswith('size='))
    except ValueError as exc:
        raise ValueError('Taille des pistes copiées impossible à déterminer.') from exc


def probe_size_target(ffmpeg_path, source, settings, cancel_event=None):
    """Renvoie (durée, bitrate vidéo) pour CE fichier, pistes incluses."""
    probe = locate_ffprobe(ffmpeg_path)
    if not probe:
        raise ValueError(
            'Le mode taille cible nécessite ffprobe (à côté de ffmpeg.exe ou dans le PATH).'
        )
    raw = _probe(probe, source, [
        '-show_entries', 'format=duration:stream=codec_type',
        '-of', 'json',
    ], cancel_event, timeout=20)
    try:
        info = json.loads(raw)
        duration = float(info['format']['duration'])
        stream_types = [stream['codec_type'] for stream in info.get('streams', [])]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError('Impossible de déterminer la durée et les pistes de la vidéo.') from exc

    if stream_types.count('video') != 1:
        raise ValueError('Le mode taille cible nécessite exactement une piste vidéo.')
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('Durée vidéo inconnue ou invalide : taille cible impossible.')

    copied = 0
    if settings.audio == 'copy' and 'audio' in stream_types:
        copied += _copied_packet_bytes(probe, source, 'a', cancel_event)
    if settings.subtitles == 'copy' and 'subtitle' in stream_types:
        copied += _copied_packet_bytes(probe, source, 's', cancel_event)
    aac_tracks = stream_types.count('audio') if settings.audio == 'aac' else 0
    bitrate = calculate_video_bitrate(
        settings.target_size_mib, duration, copied_bytes=copied, aac_tracks=aac_tracks,
    )
    return duration, bitrate
