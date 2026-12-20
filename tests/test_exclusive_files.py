"""Unit tests for unique, exclusive file name functions."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eml2pdf import libeml2pdf


class TestGetExclusiveOutfile(unittest.TestCase):
    """Test _get_exclusive_outfile function."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_needs_no_increment(self):
        """A non-existing file should NOT get an increment."""
        test_base_path = self.test_dir / 'testfile_unique.pdf'
        outfile = libeml2pdf._get_exclusive_outfile(test_base_path)
        outfile.close()
        self.assertEqual(outfile.name, str(test_base_path))

    def test_with_conflict(self):
        """File should be incremented when conflict exists."""
        existing = self.test_dir / 'testfile.pdf'
        existing.touch()
        target_file_path = self.test_dir / 'testfile_1.pdf'

        outfile = libeml2pdf._get_exclusive_outfile(existing)
        outfile.close()
        self.assertEqual(outfile.name, str(target_file_path))

    def test_needs_increment(self):
        """Existing files should get the next available increment."""
        for name in ('testfile.pdf', 'testfile_1.pdf', 'testfile_2.pdf'):
            (self.test_dir / name).touch()
        test_base_path = self.test_dir / 'testfile.pdf'
        target_file_path = self.test_dir / 'testfile_3.pdf'

        outfile = libeml2pdf._get_exclusive_outfile(test_base_path)
        outfile.close()
        self.assertEqual(outfile.name, str(target_file_path))

    def test_non_collision_errors_are_not_retried(self):
        """Only a name collision can be resolved by trying another path."""
        path = self.test_dir / 'test.pdf'
        for errors in (
            [FileNotFoundError()],
            [FileExistsError(), PermissionError()],
        ):
            with (
                self.subTest(errors=errors),
                patch('builtins.open', side_effect=errors) as opener,
            ):
                with self.assertRaises(type(errors[-1])):
                    libeml2pdf._get_exclusive_outfile(path)
                self.assertEqual(opener.call_count, len(errors))

    def test_creates_file(self):
        """File should be created and writable."""
        output_path = self.test_dir / 'writable.pdf'
        outfile = libeml2pdf._get_exclusive_outfile(output_path)
        outfile.write(b'test content')
        outfile.close()
        self.assertTrue(output_path.exists())
        self.assertEqual(output_path.read_bytes(), b'test content')
