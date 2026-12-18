"""Tests réels du moteur (ignorés si Qt ou FFmpeg ne sont pas installés)."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from config import ConversionSettings
from file_utils import replacement_signature, resolve_output_conflicts

try:
    from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
    from converter import ConversionWorker, ParallelBatchController
except ImportError:
    QCoreApplication = None


@unittest.skipUnless(QCoreApplication and shutil.which('ffmpeg') and shutil.which('ffprobe'),
                     'PySide6, FFmpeg et ffprobe sont nécessaires')
class RateIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])
        cls.ffmpeg = shutil.which('ffmpeg')
        encoders = subprocess.check_output([cls.ffmpeg, '-hide_banner', '-encoders'],
                                           text=True, stderr=subprocess.STDOUT)
        if 'libx264' not in encoders or 'libx265' not in encoders:
            raise unittest.SkipTest('Les encodeurs libx264 et libx265 sont nécessaires')
        cls.temp = tempfile.TemporaryDirectory(prefix='ffmpeg gui tests ')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.source = cls.root / 'extrait source.mp4'
        subprocess.run([
            cls.ffmpeg, '-v', 'error', '-y', '-f', 'lavfi',
            '-i', 'testsrc2=size=480x360:rate=25', '-f', 'lavfi',
            '-i', 'anoisesrc=color=pink:amplitude=0.1:sample_rate=48000:seed=42',
            '-map', '0:v', '-map', '1:a', '-t', '10', '-c:v', 'libx264',
            '-preset', 'ultrafast', '-ac', '2', '-c:a', 'aac', '-b:a', '192k',
            str(cls.source),
        ], check=True, timeout=60)

    def options(self, **kwargs):
        return ConversionSettings(rate_mode='size', target_size_mib=1.0,
                                  speed='ultrafast', subtitles='none', **kwargs)

    def run_worker(self, target, settings, cancel_at=None, **options):
        worker = ConversionWorker([self.source], self.root, self.ffmpeg,
                                  settings, targets=[target], **options)
        results, progress, states = [], [], []
        worker.batch_finished.connect(lambda *args: results.append(args))
        worker.progress_changed.connect(lambda _, value: progress.append(value))
        worker.state_changed.connect(lambda _, value: states.append(value))
        if cancel_at:
            worker.state_changed.connect(
                lambda _, state: worker.request_cancel() if state == cancel_at else None)
        worker.run()
        return results[0], progress, states

    def test_size_both_codecs_and_audio_modes(self):
        for codec, audio, container in (
            ('libx264', 'aac', 'mp4'), ('libx265', 'copy', 'mkv'),
            ('libx264', 'none', 'mkv'),
        ):
            with self.subTest(codec=codec, audio=audio):
                target = self.root / f'{codec}-{audio}.{container}'
                result, progress, states = self.run_worker(
                    target, self.options(codec=codec, audio=audio, container=container))
                self.assertEqual(result[:4], (1, 0, 0, False), result)
                self.assertIn('Passe 1/2', states)
                self.assertIn('Passe 2/2', states)
                self.assertEqual(progress, sorted(progress))
                self.assertIn(50, progress)
                self.assertEqual(progress[-1], 100)
                # Clip de test : tolérance volontairement large pour les
                # versions d'encodeurs différentes, pas de garantie générale.
                self.assertTrue(0.75 * 1024**2 < target.stat().st_size < 1.25 * 1024**2)
                self.assertFalse(list(self.root.glob('.*.part.*')))

    def test_parallel_passes(self):
        targets = [self.root / f'parallel-{i}.mkv' for i in range(2)]
        controller = ParallelBatchController(
            [self.source, self.source], self.root, self.ffmpeg,
            self.options(audio='copy'), targets, max_parallel=2,
        )
        results = []
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(controller.request_cancel)
        controller.batch_finished.connect(lambda *args: results.append(args))
        controller.finished.connect(loop.quit)
        timer.start(60000)
        controller.start()
        loop.exec()
        timer.stop()
        self.assertEqual(results[0][:4], (2, 0, 0, False), results)
        self.assertTrue(all(target.is_file() for target in targets))

    def test_cancel_before_each_pass_and_preserve_existing(self):
        for phase in ('Passe 1/2', 'Passe 2/2'):
            target = self.root / 'cancelled.mkv'
            result, _, _ = self.run_worker(target, self.options(audio='copy'), phase)
            self.assertEqual(result[:4], (0, 0, 0, True), result)
            self.assertFalse(target.exists())
            self.assertFalse(list(self.root.glob('.*.part.*')))
        target = self.root / 'existing.mkv'
        target.write_bytes(b'original')
        result, _, _ = self.run_worker(target, self.options(audio='copy'))
        self.assertEqual(result[:4], (0, 1, 0, False))
        self.assertEqual(target.read_bytes(), b'original')

    def test_replace_rename_and_cancel_keep_original(self):
        target = self.root / 'replace-video.mkv'
        target.write_bytes(b'old')
        original = self.source.read_bytes()
        settings = self.options(audio='copy')
        result, _, _ = self.run_worker(
            target, settings, 'Passe 2/2',
            replacements={0: replacement_signature(target)},
        )
        self.assertEqual(result[:4], (0, 0, 0, True), result)
        self.assertEqual(target.read_bytes(), b'old')
        result, _, _ = self.run_worker(
            target, settings, replacements={0: replacement_signature(target)},
        )
        self.assertEqual(result[:4], (1, 0, 0, False), result)
        self.assertGreater(target.stat().st_size, 3)
        former = target.read_bytes()
        renamed, replacements, ignored = resolve_output_conflicts(
            [target], [target], [self.source], lambda *args: ('rename', False))
        result, _, _ = self.run_worker(
            renamed[0], settings, replacements=replacements, ignored=ignored)
        self.assertEqual(result[:4], (1, 0, 0, False), result)
        self.assertEqual(target.read_bytes(), former)
        self.assertTrue(renamed[0].is_file())
        self.assertEqual(self.source.read_bytes(), original)

    def test_failed_replace_and_audio(self):
        from interface import AudioSettings, AudioWorker
        target = self.root / 'replace-audio.wav'
        target.write_bytes(b'old')
        settings = AudioSettings(container='wav')
        results = []
        worker = AudioWorker(
            [self.source], self.root, self.ffmpeg, settings, [target],
            replacements={0: replacement_signature(target)},
        )
        worker.state_changed.connect(lambda _, state: worker.request_cancel() if state == 'Extraction en cours' else None)
        worker.batch_finished.connect(lambda *args: results.append(args))
        worker.run()
        self.assertEqual(results[-1][:4], (0, 0, 0, True), results)
        self.assertEqual(target.read_bytes(), b'old')
        worker = AudioWorker(
            [self.source], self.root, self.ffmpeg, settings, [target],
            replacements={0: replacement_signature(target)},
        )
        worker.batch_finished.connect(lambda *args: results.append(args))
        worker.run()
        self.assertEqual(results[-1][:4], (1, 0, 0, False), results)
        self.assertEqual(target.read_bytes()[:4], b'RIFF')
        target = self.root / 'failed-video.mkv'
        target.write_bytes(b'old')
        result, _, _ = self.run_worker(
            target, ConversionSettings(rate_mode='size', target_size_mib=0.1, audio='copy'),
            replacements={0: replacement_signature(target)},
        )
        self.assertEqual(result[:4], (0, 0, 1, False), result)
        self.assertEqual(target.read_bytes(), b'old')

    def test_parallel_replacement_and_skip(self):
        sources = [self.source, self.source, self.source]
        targets = [self.root / f'parallel-conflict-{i}.mkv' for i in range(3)]
        targets[0].write_bytes(b'old replacement')
        targets[1].write_bytes(b'old ignored')
        controller = ParallelBatchController(
            sources, self.root, self.ffmpeg, self.options(audio='copy'),
            targets, max_parallel=2, replacements={0: replacement_signature(targets[0])},
            ignored={1},
        )
        results = []
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(controller.request_cancel)
        controller.batch_finished.connect(lambda *args: results.append(args))
        controller.finished.connect(loop.quit)
        timer.start(60000)
        controller.start()
        loop.exec()
        timer.stop()
        self.assertEqual(results[0][:4], (2, 1, 0, False), results)
        self.assertNotEqual(targets[0].read_bytes(), b'old replacement')
        self.assertEqual(targets[1].read_bytes(), b'old ignored')
        self.assertTrue(targets[2].is_file())

    def test_parallel_audio_replacement_and_skip(self):
        from interface import AudioSettings, AudioParallelController
        targets = [self.root / f'parallel-audio-conflict-{i}.wav' for i in range(3)]
        targets[0].write_bytes(b'old replacement')
        targets[1].write_bytes(b'old ignored')
        controller = AudioParallelController(
            [self.source] * 3, self.root, self.ffmpeg, AudioSettings(container='wav'),
            targets, max_parallel=2, replacements={0: replacement_signature(targets[0])},
            ignored={1},
        )
        results = []
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(controller.request_cancel)
        controller.batch_finished.connect(lambda *args: results.append(args))
        controller.finished.connect(loop.quit)
        timer.start(60000)
        controller.start()
        loop.exec()
        timer.stop()
        self.assertEqual(results[0][:4], (2, 1, 0, False), results)
        self.assertEqual(targets[0].read_bytes()[:4], b'RIFF')
        self.assertEqual(targets[1].read_bytes(), b'old ignored')
        self.assertEqual(targets[2].read_bytes()[:4], b'RIFF')

    def test_large_size_signal_does_not_overflow(self):
        target = self.root / 'not-created.mkv'
        worker = ConversionWorker([self.source], self.root, self.ffmpeg, targets=[target])
        measured = []
        worker.output_measured.connect(lambda _, size, status: measured.append(size))
        worker.output_measured.emit(0, 4 * 1024**3, 'Ignoré')
        self.assertEqual(measured, [4 * 1024**3])

    def test_single_pass_modes(self):
        for mode in ('crf', 'bitrate'):
            target = self.root / f'{mode}.mkv'
            result, progress, states = self.run_worker(
                target, ConversionSettings(codec='libx264', speed='ultrafast',
                                           rate_mode=mode, video_bitrate_kbps=600,
                                           subtitles='none'))
            self.assertEqual(result[:4], (1, 0, 0, False), result)
            self.assertEqual(progress[-1], 100)
            self.assertNotIn('Passe 1/2', states)
            self.assertTrue(target.is_file())


if __name__ == '__main__':
    unittest.main()
