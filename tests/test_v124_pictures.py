"""Checks for 1.2.4: JPEG recovery in every shape a profile can give a file.

Self-contained like test_v12_features: the JPEGs are generated here (a real
baseline Huffman stream with the standard tables, no third-party packages)
and every test works in a disposable folder under this directory.
"""
from pathlib import Path
import hashlib
import os
import random
import re
import struct
import sys
import tempfile
import unittest
import unittest.mock

TEST_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(os.environ.get('CAPCUT_TOOL_SOURCE', str(TEST_ROOT.parent / 'src')))))
import bdve_engine
import bdve_image

DC_TABLE = ([0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0], list(range(12)))
AC_TABLE = ([0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7D], [
    0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61, 0x07,
    0x22, 0x71, 0x14, 0x32, 0x81, 0x91, 0xA1, 0x08, 0x23, 0x42, 0xB1, 0xC1, 0x15, 0x52, 0xD1, 0xF0,
    0x24, 0x33, 0x62, 0x72, 0x82, 0x09, 0x0A, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x25, 0x26, 0x27, 0x28,
    0x29, 0x2A, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49,
    0x4A, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69,
    0x6A, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89,
    0x8A, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7,
    0xA8, 0xA9, 0xAA, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xC2, 0xC3, 0xC4, 0xC5,
    0xC6, 0xC7, 0xC8, 0xC9, 0xCA, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA, 0xE1, 0xE2,
    0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xF1, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7, 0xF8,
    0xF9, 0xFA])


def _codes(counts, symbols):
    table, code, index = {}, 0, 0
    for size in range(1, 17):
        for _ in range(counts[size - 1]):
            table[symbols[index]] = (code, size)
            code, index = code + 1, index + 1
        code <<= 1
    return table


def _segment(marker, body):
    return bytes([0xFF, marker]) + struct.pack('>H', len(body) + 2) + body


def jpeg(width=640, height=480, seed=1, metadata=b''):
    """A valid grayscale baseline JPEG with random coefficients; ``metadata`` goes before its tables."""
    rng = random.Random(seed)
    dc, ac = _codes(*DC_TABLE), _codes(*AC_TABLE)
    out, state = bytearray(), [0, 0]

    def put(value, size):
        state[0], state[1] = (state[0] << size) | value, state[1] + size
        while state[1] >= 8:
            byte = (state[0] >> (state[1] - 8)) & 0xFF
            out.append(byte)
            if byte == 0xFF:
                out.append(0)
            state[1] -= 8
            state[0] &= (1 << state[1]) - 1

    for _ in range((width // 8) * (height // 8)):
        size = rng.randint(0, 8)
        put(*dc[size])
        if size:
            put(rng.getrandbits(size), size)
        position = 1
        while position < 64:
            run, size = rng.randint(0, 3), rng.randint(1, 7)
            if rng.random() < 0.12 or position + run > 63:
                put(*ac[0x00])                  # end of block
                break
            put(*ac[run << 4 | size])
            put(rng.getrandbits(size), size)
            position += run + 1
    if state[1]:
        put((1 << (8 - state[1])) - 1, 8 - state[1])
    tables = b''.join(bytes([kind]) + bytes(counts) + bytes(symbols)
                      for kind, (counts, symbols) in ((0x00, DC_TABLE), (0x10, AC_TABLE)))
    return (b'\xff\xd8' + _segment(0xE0, b'JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00') + metadata
            + _segment(0xDB, b'\x00' + bytes(range(1, 65)))
            + _segment(0xC0, struct.pack('>BHHB', 8, height, width, 1) + b'\x01\x11\x00')
            + _segment(0xC4, tables) + _segment(0xDA, b'\x01\x01\x00\x00\x3f\x00') + bytes(out) + b'\xff\xd9')


def jumbf(content, piece=20_000):
    """``content`` as one JUMBF box split over APP11 segments, the way C2PA metadata is stored."""
    box = struct.pack('>I4s', len(content) + 8, b'jumb')
    return b''.join(_segment(0xEB, b'JP\x02\x11' + struct.pack('>I', number + 1) + box + content[start:start + piece])
                    for number, start in enumerate(range(0, len(content), piece)))


def wrap(plain, step, length, key):
    """Scramble like CapCut BDVE Type 1 and append the trailer."""
    out = bytearray(plain)
    table = bytes(value ^ key for value in range(256))
    for start in range(0, len(out), step):
        stop = min(start + length, len(out))
        out[start:stop] = out[start:stop].translate(table)
    digest = hashlib.sha256(step.to_bytes(4, 'big') + length.to_bytes(4, 'big') + bytes([key])).digest()
    crpt = struct.pack('>I4sII', 48, b'crpt', 1, 3) + digest
    return bytes(out) + struct.pack('>I4s', 68, b'bdve') + crpt + struct.pack('>I4sI', 12, b'size', 68)


PLAIN = jpeg()
THUMBNAIL = jpeg(480, 320, seed=7)
SIGNATURE = bytes(random.Random(11).getrandbits(8) for _ in range(1500))
# Like the C2PA metadata of an AI picture: labels, a claim thumbnail longer than one segment, a
# signature (bytes that give no clue at all) and zero padding.
C2PA_LIKE = jpeg(metadata=jumbf(b'c2pa.assertions\x00c2pa.thumbnail.claim.jpeg\x00' + THUMBNAIL
                                + SIGNATURE + bytes(4000) + SIGNATURE[:300]))


class Workspace(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='v124-', dir=TEST_ROOT)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob('*') if p.is_file())

    def repair(self, wrapped, name='in.jpg'):
        source = self.root / name
        source.write_bytes(wrapped)
        self.logs = []
        return bdve_engine.repair_file(source, self.root / 'out' / (name + '_FIXED.jpg'), log=self.logs.append)

    def assert_restored(self, plain, step, length, key, proof, name='in.jpg'):
        result = self.repair(wrap(plain, step, length, key), name)
        self.assertEqual((result['status'], result.get('proof')), ('repaired', proof), result.get('reason'))
        self.assertEqual(Path(result['destination']).read_bytes(), plain)
        return result


class GeneratedPictureTests(unittest.TestCase):
    def test_generated_jpegs_are_complete_baseline_pictures(self):
        for plain in (PLAIN, THUMBNAIL, C2PA_LIKE):
            info = bdve_image.inspect(plain, len(plain), 'jpeg', strict=True)
            self.assertEqual(info['validation'], 'structure_and_entropy_data')
        self.assertEqual(len(AC_TABLE[1]), 162)
        self.assertGreater(len(PLAIN), 60_000)
        self.assertGreater(len(C2PA_LIKE) - len(PLAIN), 20_000 + 5_000)    # the thumbnail spans two segments

    def test_strict_inspection_rejects_a_broken_or_padded_picture(self):
        cut = PLAIN[:len(PLAIN) // 2] + b'\xff\xd9'
        for damaged in (PLAIN + b'\x00\x00', cut):
            with self.assertRaises(bdve_image.ImageError):
                bdve_image.inspect(damaged, len(damaged), 'jpeg', strict=True)
        self.assertEqual(bdve_image.inspect(PLAIN + b'\x00', len(PLAIN) + 1, 'jpeg')['width'], 640)


class WholeFileTests(Workspace):
    """No plain byte in the file: both the step and the length lie past its end."""

    def test_jpeg_scrambled_from_end_to_end_is_proven_by_elimination(self):
        n = len(PLAIN)
        for step, length, key in ((n + 5000, n + 100, 0x2A), (2 * n, n, 0xD8), (1_000_003, 999_000, 0xFF)):
            with self.subTest(step=step, length=length):
                result = self.assert_restored(PLAIN, step, length, key, 'elimination', f'{step}.jpg')
                self.assertEqual(result['video_info']['validation'], 'structure_and_entropy_data')

    def test_c2pa_like_jpeg_scrambled_from_end_to_end(self):
        n = len(C2PA_LIKE)
        self.assert_restored(C2PA_LIKE, n + 31, n + 7, 0x5C, 'elimination')

    def test_a_hidden_gap_is_found_instead_of_assuming_the_whole_file(self):
        # Three plain bytes in the middle of the picture data, away from every stuffing clue: the file
        # looks scrambled from end to end, and only hashing the profiles with a gap shows it is not.
        n, key = len(PLAIN), 0x61
        clues = {offset for offset in range(n - 1) if PLAIN[offset] in (0xFF, 0xFF ^ key)}
        step = next(s for s in range(n // 2 + 2000, n) if not clues & set(range(s - 8, s + 4)))
        result = self.assert_restored(PLAIN, step, step - 3, key, 'parameter_hash')
        self.assertEqual(result['profile'], {'step': step, 'length': step - 3, 'key': key})

    def test_too_little_evidence_is_refused_not_guessed(self):
        n = len(PLAIN)
        with unittest.mock.patch.object(bdve_image, 'EXHAUST_HASHES_PER_WORKER', 0):
            result = self.repair(wrap(PLAIN, n + 5000, n + 100, 0x2A))
        self.assertEqual(result['status'], 'unsupported')
        self.assertEqual(self.files(), ['in.jpg'])


class SingleBoundaryTests(Workspace):
    """One change from scrambled to plain: the period is longer than the file."""

    def test_boundary_in_the_picture_data(self):
        n = len(PLAIN)
        result = self.assert_restored(PLAIN, n + 777, n // 2, 0x44, 'parameter_hash')
        self.assertEqual(result['profile'], {'step': n + 777, 'length': n // 2, 'key': 0x44})

    def test_boundary_in_a_thumbnail_split_over_two_segments(self):
        second = [found.start() for found in re.finditer(b'\xff\xeb..JP', C2PA_LIKE, re.DOTALL)][1]
        self.assertLess(second + 5_000, C2PA_LIKE.index(SIGNATURE[:16]))   # the thumbnail runs on in segment 2
        for length in (second + 5_000, 12_345):                 # in the thumbnail: after and before the split
            with self.subTest(length=length):
                self.assert_restored(C2PA_LIKE, len(C2PA_LIKE) + 4_321, length, 0x9D, 'parameter_hash', f'{length}.jpg')
                self.assertTrue(any('decoding narrows' in line for line in self.logs), self.logs)

    def test_boundary_in_zero_padding_is_exact(self):
        padding = C2PA_LIKE.index(bytes(1500))
        self.assert_restored(C2PA_LIKE, 900_001, padding + 700, 0x3E, 'parameter_hash')

    def test_boundary_where_nothing_shows_it_is_searched_or_refused(self):
        # Inside the signature there is no clue at all, so every offset of it is a candidate.
        length = C2PA_LIKE.index(SIGNATURE[:16]) + 700
        wrapped = wrap(C2PA_LIKE, len(C2PA_LIKE) + 99, length, 0x17)
        with unittest.mock.patch.object(bdve_image, 'SINGLE_HASHES_PER_WORKER', 10):
            self.assertEqual(self.repair(wrapped, 'refused.jpg')['status'], 'unsupported')
        self.assertEqual(self.files(), ['refused.jpg'])
        if bdve_image._native() is not None:        # minutes of hashing without the fast library
            result = self.repair(wrapped, 'searched.jpg')
            self.assertEqual((result['status'], result['proof']), ('repaired', 'parameter_hash'))
            self.assertEqual(Path(result['destination']).read_bytes(), C2PA_LIKE)


class ShortPeriodTests(Workspace):
    """A period shorter than the file, down to one far shorter than the gaps between clues."""

    def test_periods_of_every_size(self):
        n = len(PLAIN)
        for step, length, key in ((n // 3 + 11, n // 5, 0x5A), (n - 1000, 2000, 0xC3), (4096, 4000, 0x01),
                                  (701, 450, 0x81), (9_973, 37, 0xEE)):
            with self.subTest(step=step, length=length):
                result = self.assert_restored(PLAIN, step, length, key, 'parameter_hash', f'{step}.jpg')
                self.assertEqual(result['profile'], {'step': step, 'length': length, 'key': key})

    def test_c2pa_like_jpeg_with_boundaries_in_its_metadata(self):
        for step, length, key in ((17_001, 9_000, 0x2A), (50_000, 49_000, 0xD5)):
            with self.subTest(step=step):
                self.assert_restored(C2PA_LIKE, step, length, key, 'parameter_hash', f'{step}.jpg')


class SearchTests(unittest.TestCase):
    def test_feasible_lengths_match_the_definition(self):
        rng = random.Random(3)
        for _ in range(300):
            end = rng.randint(50, 4000)
            step, length = rng.randint(2, end + 50), 0
            length = rng.randint(1, step)
            offsets = rng.sample(range(end), rng.randint(1, min(end, 60)))
            scrambled = sorted(o for o in offsets if o % step < length)
            plain = sorted(o for o in offsets if o % step >= length)
            for trial in {step, rng.randint(2, end + 50), max(2, step // 2), step * 2}:
                fits = [candidate for candidate in range(1, trial + (1 if plain else 0))
                        if all(o % trial < candidate for o in scrambled) and all(o % trial >= candidate for o in plain)]
                low, high = bdve_image._feasible(trial, end, scrambled, plain)
                self.assertEqual(list(range(low, high + 1)) if low <= high else [], fits, (trial, end))

    def test_fast_library_and_python_find_the_same_profile(self):
        step, length, key = 300_123, 4_567, 0xB7
        target = hashlib.sha256(step.to_bytes(4, 'big') + length.to_bytes(4, 'big') + bytes([key])).digest()
        lengths = list(range(length - 3, length + 3))
        answers = []
        for library in ([bdve_image._native()] if bdve_image._native() is not None else []) + [None]:
            with unittest.mock.patch.object(bdve_image, '_native_library', [library]):
                answers.append(bdve_image._search_steps(299_000, 301_000, lengths, key, target,
                                                        lambda: None, lambda done: None))
                self.assertIsNone(bdve_image._search_steps(1, 2_000, lengths, key, target,
                                                           lambda: None, lambda done: None))
        self.assertEqual(set(answers), {(step, length)})

    def test_recovery_without_the_fast_library(self):
        n = len(PLAIN)
        with tempfile.TemporaryDirectory(prefix='v124-', dir=TEST_ROOT) as folder, \
                unittest.mock.patch.object(bdve_image, '_native_library', [None]):
            for name, (step, length, proof) in {'whole.jpg': (n + 9, n + 5, 'elimination'),
                                                'multi.jpg': (n // 4, n // 9, 'parameter_hash')}.items():
                source = Path(folder) / name
                source.write_bytes(wrap(PLAIN, step, length, 0x6B))
                result = bdve_engine.repair_file(source, Path(folder) / 'out' / (name + '_FIXED.jpg'))
                self.assertEqual((result['status'], result.get('proof')), ('repaired', proof))
                self.assertEqual(Path(result['destination']).read_bytes(), PLAIN)


if __name__ == '__main__':
    unittest.main()
