"""Tests réels du moteur (ignorés si Qt ou FFmpeg ne sont pas installés)."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from config import ConversionSettings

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

    def run_worker(self, target, settings, cancel_at=None):
        worker = ConversionWorker([self.source], self.root, self.ffmpeg,
                                  settings, targets=[target])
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
