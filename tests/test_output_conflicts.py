"""Planification et remplacements : aucune modification avant autorisation."""
import os
import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from file_utils import (
    resolve_output_conflicts, replacement_signature, publish_conversion,
)


class OutputConflictTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source_dir = self.root / 'sources'
        self.source_dir.mkdir()
        self.output = self.root / 'output'
        self.output.mkdir()

    def files(self, names):
        sources = [self.source_dir / name for name in names]
        targets = [self.output / name for name in names]
        for source, target in zip(sources, targets):
            source.write_bytes(b'source')
            target.write_bytes(b'old')
        return sources, targets

    def test_rename_apply_all_reserves_other_rows(self):
        sources, targets = self.files(['video.mkv', 'video (2).mkv', 'other.mkv'])
        targets[1].unlink()  # Cette destination est prévue, mais pas encore créée.
        (self.output / 'video (3).mkv').write_bytes(b'existing')
        ask = Mock(return_value=('rename', True))
        planned, replacements, skipped = resolve_output_conflicts(targets, targets, sources, ask)
        self.assertEqual([p.name for p in planned], ['video (4).mkv', 'video (2).mkv', 'other (2).mkv'])
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(replacements, {})
        self.assertEqual(skipped, set())
        self.assertEqual(targets[0].read_bytes(), b'old')
        self.assertFalse(planned[0].exists())

    def test_second_rename_uses_original_stem(self):
        sources, targets = self.files(['video.mkv'])
        renamed = self.output / 'video (2).mkv'
        renamed.write_bytes(b'old second')
        plan = resolve_output_conflicts([renamed], targets, sources, Mock(return_value=('rename', False)))
        self.assertEqual(plan[0][0].name, 'video (3).mkv')

    def test_cancel_aborts_whole_plan_without_writes(self):
        sources, targets = self.files(['a.mkv', 'b.mkv'])
        ask = Mock(side_effect=[('replace', False), ('cancel', False)])
        self.assertIsNone(resolve_output_conflicts(targets, targets, sources, ask))
        self.assertEqual([p.read_bytes() for p in targets], [b'old', b'old'])

    def test_replace_and_skip_and_fresh_choice_next_batch(self):
        sources, targets = self.files(['a.mkv', 'b.mkv', 'c.mkv'])
        ask = Mock(side_effect=[('replace', False), ('skip', True)])
        planned, replacements, skipped = resolve_output_conflicts(targets, targets, sources, ask)
        self.assertEqual(planned, targets)
        self.assertEqual(replacements, {0: replacement_signature(targets[0])})
        self.assertEqual(skipped, {1, 2})
        ask2 = Mock(return_value=('cancel', False))
        self.assertIsNone(resolve_output_conflicts(targets, targets, sources, ask2))
        ask2.assert_called_once()

    def test_non_file_cannot_be_replaced_even_with_apply_all(self):
        sources, targets = self.files(['a.mkv', 'b.mkv'])
        targets[1].unlink()
        targets[1].mkdir()
        ask = Mock(side_effect=[('replace', True), ('rename', False)])
        planned, replacements, _ = resolve_output_conflicts(targets, targets, sources, ask)
        self.assertEqual(planned[1].name, 'b (2).mkv')
        self.assertEqual(list(replacements), [0])
        self.assertFalse(ask.call_args_list[1].args[2])
        self.assertTrue(targets[1].is_dir())

    def test_publish_replacement_on_success(self):
        sources, targets = self.files(['a.mkv'])
        temporary = self.output / '.partial'
        temporary.write_bytes(b'new')
        signature = replacement_signature(targets[0])
        self.assertEqual(targets[0].read_bytes(), b'old')
        self.assertTrue(publish_conversion(temporary, targets[0], signature, sources))
        self.assertEqual(targets[0].read_bytes(), b'new')
        self.assertFalse(temporary.exists())
        self.assertEqual(sources[0].read_bytes(), b'source')

    def test_failure_does_not_remove_original(self):
        sources, targets = self.files(['a.mkv'])
        temporary = self.output / '.partial'
        temporary.write_bytes(b'new')
        with patch('file_utils.os.replace', side_effect=PermissionError('locked')):
            with self.assertRaises(PermissionError):
                publish_conversion(temporary, targets[0], replacement_signature(targets[0]), sources)
        self.assertEqual(targets[0].read_bytes(), b'old')
        self.assertEqual(temporary.read_bytes(), b'new')

    def test_exclusive_fallback_failure_does_not_remove_existing(self):
        sources, targets = self.files(['a.mkv'])
        partial = self.output / '.partial'
        partial.write_bytes(b'new')
        with patch('file_utils.os.link', side_effect=OSError(errno.EACCES, 'unsupported')), \
                patch('pathlib.Path.open', side_effect=PermissionError('locked')):
            with self.assertRaises(PermissionError):
                publish_conversion(partial, targets[0], sources=sources)
        self.assertEqual(targets[0].read_bytes(), b'old')

    def test_refuse_changed_destination(self):
        sources, targets = self.files(['a.mkv'])
        signature = replacement_signature(targets[0])
        targets[0].write_bytes(b'changed elsewhere')
        partial = self.output / '.partial'
        partial.write_bytes(b'new')
        with self.assertRaisesRegex(ValueError, 'modifiée'):
            publish_conversion(partial, targets[0], signature, sources)
        self.assertEqual(targets[0].read_bytes(), b'changed elsewhere')
        self.assertEqual(partial.read_bytes(), b'new')

    def test_refuse_source_and_hardlink(self):
        sources, targets = self.files(['a.mkv'])
        with self.assertRaisesRegex(ValueError, 'source'):
            resolve_output_conflicts(sources, sources, sources, Mock())
        targets[0].unlink()
        try:
            os.link(sources[0], targets[0])
        except OSError:
            self.skipTest('Liens physiques non supportés')
        with self.assertRaisesRegex(ValueError, 'source'):
            resolve_output_conflicts(targets, targets, sources, Mock())

    def test_late_collision_is_never_overwritten(self):
        sources, targets = self.files(['a.mkv'])
        partial = self.output / '.partial'
        partial.write_bytes(b'new')
        self.assertFalse(publish_conversion(partial, targets[0], sources=sources))
        self.assertEqual(targets[0].read_bytes(), b'old')


if __name__ == '__main__':
    unittest.main()
