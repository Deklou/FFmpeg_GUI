"""Contrôle du débit et de la taille : calcul, presets et commandes."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from config import ConversionSettings, PresetStore, build_command
from target_size import calculate_video_bitrate, probe_size_target


class RateControlTests(unittest.TestCase):
    def test_existing_settings_still_use_crf(self):
        old = ConversionSettings.from_dict({'codec': 'libx264', 'crf': 23})
        command = build_command('ffmpeg', 'source.mkv', 'dest.mkv', old)
        self.assertEqual(old.rate_mode, 'crf')
        self.assertEqual(command[command.index('-crf') + 1], '23')
        self.assertNotIn('-b:v', command)

    def test_bitrate_is_exclusive_with_crf(self):
        settings = ConversionSettings(rate_mode='bitrate', video_bitrate_kbps=2500)
        command = build_command('ffmpeg', 'source.mkv', 'dest.mkv', settings)
        self.assertEqual(command[command.index('-b:v') + 1], '2500k')
        self.assertNotIn('-crf', command)
        self.assertIn('-c:a', command)
        self.assertIn('-c:s', command)

    def test_size_two_pass_commands_for_each_codec(self):
        for codec in ('libx264', 'libx265'):
            with self.subTest(codec=codec):
                opts = ConversionSettings(codec=codec, rate_mode='size')
                first = build_command('ffmpeg', 'source.mkv', 'dest.mkv', opts,
                                      video_bitrate_kbps=1000, pass_number=1)
                second = build_command('ffmpeg', 'source.mkv', 'dest.mkv', opts,
                                       video_bitrate_kbps=1000, pass_number=2)
                for command in (first, second):
                    self.assertNotIn('-crf', command)
                    self.assertEqual(command[command.index('-b:v') + 1], '1000k')
                self.assertEqual(first[-3:], ['-f', 'null', '-'])
                self.assertNotIn('dest.mkv', first)
                self.assertNotIn('0:a?', first)
                self.assertNotIn('0:s?', first)
                self.assertIn('0:a?', second)
                self.assertIn('0:s?', second)
                self.assertEqual(second[-1], 'dest.mkv')
                if codec == 'libx264':
                    self.assertEqual(first[first.index('-pass') + 1], '1')
                    self.assertEqual(second[second.index('-pass') + 1], '2')
                else:
                    self.assertIn('pass=1:stats=ffmpeg-pass', first)
                    self.assertIn('pass=2:stats=ffmpeg-pass', second)

    def test_budget_accounts_for_pistes_and_duration(self):
        self.assertEqual(calculate_video_bitrate(100, 100), 8220)
        self.assertEqual(calculate_video_bitrate(100, 100, aac_tracks=2), 7836)
        self.assertEqual(calculate_video_bitrate(100, 100, copied_bytes=10_000_000), 7420)
        self.assertGreater(calculate_video_bitrate(100, 100),
                           calculate_video_bitrate(100, 200))
        with self.assertRaises(ValueError):
            calculate_video_bitrate(1, 100, aac_tracks=2)
        for duration in (0, -1, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                calculate_video_bitrate(100, duration)

    def test_probe_counts_copied_tracks_and_ignores_side_data(self):
        info = '{"format":{"duration":"100"},"streams":[' + ','.join(
            '{"codec_type":"%s"}' % kind for kind in ('video', 'audio', 'audio', 'subtitle')
        ) + ']}'
        with patch('target_size.locate_ffprobe', return_value='ffprobe'), \
             patch('target_size._probe', side_effect=[
                 info, 'size=150|side_data=skip\nsize=250\n', 'size=500\n',
             ]):
            duration, rate = probe_size_target('ffmpeg', 'file.mkv', ConversionSettings(rate_mode='size'))
        self.assertEqual(duration, 100)
        self.assertEqual(rate, calculate_video_bitrate(500, 100, copied_bytes=900))

    def test_invalid_options_and_missing_probe(self):
        base = ConversionSettings(rate_mode='size')
        with self.assertRaises(ValueError):
            replace(base, target_size_mib=0).validate()
        with self.assertRaises(ValueError):
            replace(base, target_size_mib=float('nan')).validate()
        with self.assertRaises(ValueError):
            replace(base, rate_mode='bitrate', video_bitrate_kbps=-5).validate()
        with self.assertRaises(ValueError):
            build_command('ffmpeg', 'in.mkv', 'out.mkv', base)
        with patch('target_size.locate_ffprobe', return_value=''):
            with self.assertRaisesRegex(ValueError, 'ffprobe'):
                probe_size_target('ffmpeg', 'file.mkv', base)

    def test_presets_roundtrip_and_legacy(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'presets.json'
            path.write_text('{"legacy": {"crf": 21}}', encoding='utf-8')
            store = PresetStore(path)
            self.assertEqual(store.custom['legacy']['rate_mode'], 'crf')
            for mode in ('bitrate', 'size'):
                options = ConversionSettings(rate_mode=mode, video_bitrate_kbps=1700,
                                             target_size_mib=42.5)
                store.set(mode, options.to_dict())
                self.assertEqual(PresetStore(path).custom[mode], options.to_dict())


if __name__ == '__main__':
    unittest.main()
