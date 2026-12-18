"""Moteur de conversion FFmpeg, séquentiel ou parallèle, non bloquant."""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from PySide6.QtCore import QThread, Signal, QObject
from config import ConversionSettings, build_command
from file_utils import publish_without_overwrite
from metrics import parse_speed, parse_out_time, estimate_remaining
from target_size import locate_ffprobe, probe_size_target

def locate_ffmpeg():
    """Détecte FFmpeg fourni à côté de l'application ou installé via PATH.

    Ne privilégie aucun emplacement personnel ni aucun dossier utilisateur.
    """
    import sys
    root = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
    candidates = (root / 'ffmpeg.exe', root / 'ffmpeg', root / 'bin' / 'ffmpeg.exe', root / 'bin' / 'ffmpeg')
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which('ffmpeg') or ''


def probe_duration(ffmpeg_path, source):
    """Durée en secondes ; None lorsque ffprobe n'est pas accessible."""
    candidate = locate_ffprobe(ffmpeg_path)
    if not candidate:
        return None
    try:
        result = subprocess.run([candidate, '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(source)], capture_output=True, text=True, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        duration = float(result.stdout.strip()) if result.returncode == 0 else 0
        return duration if duration > 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None

class ConversionWorker(QThread):
    state_changed = Signal(int, str)
    progress_changed = Signal(int, int)
    timing_started = Signal(int)
    timing_updated = Signal(int, float, float, float, float)
    timing_finished = Signal(int, float)
    output_measured = Signal(int, int, str)
    batch_finished = Signal(int, int, int, bool, list)

    def __init__(self, sources, output_folder, ffmpeg_path, settings=None, parent=None, targets=None):
        super().__init__(parent)
        self.sources = list(sources)
        self.targets = [Path(p) for p in targets] if targets is not None else [Path(output_folder) / (Path(p).stem + '.' + (settings.container if settings else 'mkv')) for p in sources]
        if len(self.targets) != len(self.sources):
            raise ValueError('Le nombre de destinations ne correspond pas aux sources.')
        self.output_folder = Path(output_folder)
        self.ffmpeg_path = str(ffmpeg_path)
        self.settings = settings if settings is not None else ConversionSettings()
        self.settings.validate()
        self.cancel_event = threading.Event()
        self._process = None
        self._process_lock = threading.Lock()

    def request_cancel(self):
        self.cancel_event.set()
        with self._process_lock:
            process = self._process
        if process and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass

    def _encode_pass(self, command, index, durations, started_at,
                     pass_index=0, pass_count=1, cwd=None):
        """Exécute une passe, avec progression cumulée et annulation."""
        if self.cancel_event.is_set():
            raise InterruptedError('Conversion annulée.')
        recent_errors = []
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, errors='replace', cwd=cwd,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        with self._process_lock:
            self._process = process

        def read_errors():
            for line in process.stderr:
                recent_errors.append(line.rstrip())
                if len(recent_errors) > 25:
                    del recent_errors[0]

        stderr_reader = threading.Thread(target=read_errors, daemon=True)
        try:
            stderr_reader.start()
            if self.cancel_event.is_set() and process.poll() is None:
                process.terminate()
            progress_block = {}
            duration = durations.get(index)
            last_percent = pass_index * 100 // pass_count
            for raw_line in process.stdout:
                if self.cancel_event.is_set():
                    break
                key, separator, value = raw_line.strip().partition('=')
                if not separator:
                    continue
                progress_block[key] = value
                if key != 'progress':
                    continue
                encoded_seconds = parse_out_time(progress_block)
                speed = parse_speed(progress_block.get('speed'))
                elapsed = time.monotonic() - started_at
                remaining = estimate_remaining(duration, encoded_seconds, speed)
                if remaining is not None:
                    # La vitesse de la passe suivante n'est qu'une estimation.
                    remaining += (pass_count - pass_index - 1) * duration / speed
                pending = [durations.get(i) for i in range(index + 1, len(self.sources))]
                if remaining is not None and all(p is not None for p in pending):
                    batch_remaining = remaining + sum(pending) * pass_count / speed
                else:
                    batch_remaining = None
                if duration and encoded_seconds is not None:
                    fraction = min(1.0, max(0.0, encoded_seconds / duration))
                    percent = min((pass_index + 1) * 100 // pass_count - 1,
                                  int((pass_index + fraction) / pass_count * 100))
                    last_percent = max(last_percent, percent)
                    self.progress_changed.emit(index, last_percent)
                self.timing_updated.emit(
                    index, elapsed, remaining if remaining is not None else -1.0,
                    speed if speed is not None else -1.0,
                    batch_remaining if batch_remaining is not None else -1.0,
                )
                progress_block.clear()
            if self.cancel_event.is_set() and process.poll() is None:
                process.terminate()
            exit_code = process.wait()
            stderr_reader.join(timeout=2)
            if self.cancel_event.is_set():
                raise InterruptedError('Conversion annulée.')
            if exit_code != 0:
                raise ValueError(' | '.join(recent_errors[-4:]) or 'FFmpeg a échoué')
        finally:
            if process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if stderr_reader.is_alive():
                stderr_reader.join(timeout=2)
            process.stdout.close()
            process.stderr.close()
            with self._process_lock:
                self._process = None

    def run(self):
        done, skipped, failed = (0, 0, 0)
        errors = []
        try:
            self.output_folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.batch_finished.emit(0, 0, len(self.sources), False, [str(exc)])
            return
        durations = {}
        for index, filename in enumerate(self.sources):
            if self.cancel_event.is_set():
                break
            source = Path(filename)
            target = self.targets[index]
            if target.exists() or not source.is_file():
                durations[index] = 0.0
            else:
                durations[index] = probe_duration(self.ffmpeg_path, source)
        for index, filename in enumerate(self.sources):
            if self.cancel_event.is_set():
                break
            source = Path(filename)
            target = self.targets[index]
            if target.exists():
                skipped += 1
                try:
                    self.output_measured.emit(index, target.stat().st_size, 'Déjà converti')
                except OSError:
                    pass
                self.state_changed.emit(index, 'Déjà converti')
                self.progress_changed.emit(index, 100)
                continue
            if not source.is_file():
                failed += 1
                self.state_changed.emit(index, 'Source introuvable')
                errors.append(f'{source.name} : source introuvable')
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                failed += 1
                self.state_changed.emit(index, 'Erreur')
                errors.append(f'{source.name} : création du dossier impossible ({exc})')
                continue
            size_mode = self.settings.rate_mode == 'size'
            self.state_changed.emit(index, 'Analyse taille cible' if size_mode else 'Conversion en cours')
            self.progress_changed.emit(index, 0)
            temporary = target.parent / f'.{target.stem}.{uuid.uuid4().hex}.part.{self.settings.container}'
            started_at = time.monotonic()
            self.timing_started.emit(index)
            pass_directory = None
            try:
                if size_mode:
                    duration, bitrate = probe_size_target(
                        self.ffmpeg_path, source, self.settings, self.cancel_event,
                    )
                    durations[index] = duration
                    # Les fichiers stats x264/x265 sont isolés et nettoyés,
                    # même avec plusieurs conversions en parallèle.
                    pass_directory = tempfile.TemporaryDirectory(prefix='ffmpeg-gui-pass-')
                    executable = shutil.which(self.ffmpeg_path) or self.ffmpeg_path
                    executable = str(Path(executable).resolve())
                    for pass_index in range(2):
                        if self.cancel_event.is_set():
                            raise InterruptedError('Conversion annulée.')
                        self.state_changed.emit(index, f'Passe {pass_index + 1}/2')
                        command = build_command(
                            executable, source.resolve(), temporary.resolve(), self.settings,
                            video_bitrate_kbps=bitrate, pass_number=pass_index + 1,
                        )
                        self._encode_pass(
                            command, index, durations, started_at, pass_index, 2,
                            cwd=pass_directory.name,
                        )
                        if pass_index == 0:
                            self.progress_changed.emit(index, 50)
                else:
                    command = build_command(self.ffmpeg_path, source, temporary, self.settings)
                    self._encode_pass(command, index, durations, started_at)
                if self.cancel_event.is_set():
                    raise InterruptedError('Conversion annulée.')
                if target.exists():
                    skipped += 1
                    try:
                        self.output_measured.emit(index, target.stat().st_size, 'Déjà converti')
                    except OSError:
                        pass
                    self.state_changed.emit(index, 'Déjà converti')
                    self.progress_changed.emit(index, 100)
                else:
                    if publish_without_overwrite(temporary, target):
                        done += 1
                        self.state_changed.emit(index, 'Terminé')
                        label = 'Terminé'
                    else:
                        # Une autre application a pu créer la sortie entre
                        # le contrôle initial et la fin de l'encodage.
                        skipped += 1
                        self.state_changed.emit(index, 'Déjà converti')
                        label = 'Déjà converti'
                    try:
                        self.output_measured.emit(index, target.stat().st_size, label)
                    except OSError:
                        pass
                    self.progress_changed.emit(index, 100)
            except InterruptedError:
                self.state_changed.emit(index, 'Annulé')
                break
            except (OSError, ValueError) as exc:
                failed += 1
                self.state_changed.emit(index, 'Erreur')
                errors.append(f'{source.name} : {exc}')
            finally:
                self.timing_finished.emit(index, time.monotonic() - started_at)
                durations[index] = 0.0
                if pass_directory is not None:
                    try:
                        pass_directory.cleanup()
                    except OSError:
                        pass
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.batch_finished.emit(done, skipped, failed, self.cancel_event.is_set(), errors)

class ParallelBatchController(QObject):
    state_changed = Signal(int, str)
    progress_changed = Signal(int, int)
    timing_started = Signal(int)
    timing_updated = Signal(int, float, float, float, float)
    timing_finished = Signal(int, float)
    output_measured = Signal(int, int, str)
    batch_finished = Signal(int, int, int, bool, list)
    finished = Signal()

    def __init__(self, sources, output_folder, ffmpeg_path, settings, targets, max_parallel=2, parent=None):
        super().__init__(parent)
        if len(sources) != len(targets):
            raise ValueError('Les sources et destinations doivent correspondre.')
        if not 1 <= max_parallel <= 4:
            raise ValueError('Le parallélisme doit être entre 1 et 4.')
        self.sources = list(sources)
        self.targets = list(targets)
        self.output_folder = output_folder
        self.ffmpeg_path = ffmpeg_path
        self.settings = settings
        self.max_parallel = max_parallel
        self._active = {}
        self._next_index = 0
        self._results = {}
        self._cancelled = False
        self._started = False
        self._finished = False

    def start(self):
        if self._started:
            return
        self._started = True
        self._fill_slots()

    def _fill_slots(self):
        if self._finished:
            return
        while not self._cancelled and len(self._active) < self.max_parallel and (self._next_index < len(self.sources)):
            index = self._next_index
            self._next_index += 1
            worker = ConversionWorker([self.sources[index]], self.output_folder, self.ffmpeg_path, settings=self.settings, targets=[self.targets[index]], parent=self)
            self._active[index] = worker
            worker.state_changed.connect(lambda _i, state, row=index: self.state_changed.emit(row, state))
            worker.progress_changed.connect(lambda _i, percent, row=index: self.progress_changed.emit(row, percent))
            worker.timing_started.connect(lambda _i, row=index: self.timing_started.emit(row))
            worker.timing_updated.connect(lambda _i, elapsed, remaining, speed, _batch, row=index: self.timing_updated.emit(row, elapsed, remaining, speed, -1.0))
            worker.timing_finished.connect(lambda _i, elapsed, row=index: self.timing_finished.emit(row, elapsed))
            worker.output_measured.connect(lambda _i, size, status, row=index: self.output_measured.emit(row, size, status))
            worker.batch_finished.connect(lambda done, skipped, failed, cancelled, errors, row=index: self._results.__setitem__(row, (done, skipped, failed, errors)))
            worker.finished.connect(lambda row=index: self._worker_finished(row))
            worker.finished.connect(worker.deleteLater)
            worker.start()
        if not self._active and (self._cancelled or self._next_index >= len(self.sources)):
            self._finish()

    def _worker_finished(self, index):
        self._active.pop(index, None)
        self._fill_slots()

    def request_cancel(self):
        if self._finished:
            return
        self._cancelled = True
        for index in range(self._next_index, len(self.sources)):
            self.state_changed.emit(index, 'Annulé')
        for worker in list(self._active.values()):
            worker.request_cancel()
        if not self._active:
            self._finish()

    def _finish(self):
        if self._finished:
            return
        self._finished = True
        done = sum((result[0] for result in self._results.values()))
        skipped = sum((result[1] for result in self._results.values()))
        failed = sum((result[2] for result in self._results.values()))
        errors = [error for result in self._results.values() for error in result[3]]
        self.batch_finished.emit(done, skipped, failed, self._cancelled, errors)
        self.finished.emit()
