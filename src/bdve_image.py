"""BDVE Type 1 recovery support for still images (PNG and JPEG).

CapCut wraps cached pictures exactly like videos: one key byte is XOR-ed over
the first ``length`` bytes of every ``step``-byte period, and a ``bdve``
trailer stores SHA-256(step, length, key). Video discovery reads MP4 sample
tables; pictures need their own evidence of which bytes are scrambled:

* PNG  - every chunk carries a CRC-32, so a chunk validates only in its true
  state, and a chunk that straddles a boundary pins that boundary exactly.
  When periods are shorter than a chunk no CRC can match; the chunk headers
  (an IDAT repeats the previous one) and the closing IEND are then known
  plaintext, and each of their bytes proves its own state.
* JPEG - inside entropy-coded data 0xFF is always followed by 0x00 or RSTn,
  so any other follower proves which state that byte is in. The segment
  headers before the picture data are read in whichever state fits, which
  shows where that data begins; pictures embedded in the metadata
  (thumbnails) and its zero padding give hints for the stretches in between.

Evidence only narrows the search; the trailer hash decides. Three shapes of
file follow from where the period boundaries fall:

* a period shorter than the file - the states change back and forth, which
  bounds the step, and the few profiles left are hashed ("parameter_hash");
* one change from scrambled to plain - the period is longer than the file
  and nothing shows the step, so steps up to MAX_STEP are hashed for the
  lengths the boundary allows ("parameter_hash");
* no plain byte at all - the true profile cannot be found (its step and
  length both lie past the end of the file) and need not be: every profile
  that has a boundary inside the file and fits the proven states is hashed,
  and when none matches the file is scrambled from end to end
  ("elimination" for JPEG). A PNG in that shape is accepted when every chunk
  CRC maps the whole file ("structure").

A JPEG has no checksum, and a garbled stretch inside metadata or between two
0xFF bytes passes any syntax check - and usually a decoder too - so a JPEG
is never accepted on its looks alone: always by the hash, directly or by
elimination.

This module never writes files and does not import the engine.
"""
from __future__ import annotations

import bisect
import concurrent.futures as futures
import hashlib
import os
import re
import sys
import zlib

import bdve_reference as reference

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
SUFFIXES = {"png": (".png",), "jpeg": (".jpg", ".jpeg")}

MAX_SPLIT_CHUNK = 1 << 18     # largest PNG chunk whose boundary search uses the lookup table
MAX_SCAN_CHUNK = 1 << 23      # larger ones (C2PA metadata, single-IDAT pictures) are walked instead
MAX_PAIR_CHUNK = 1 << 17      # largest chunk searched for a scrambled stretch lying wholly inside it
EXACT_SPLITS = 16             # exact boundaries wanted before skipping the search
MIN_RUN = 24                  # consecutive agreeing JPEG clues outside the picture data that count as a hint
JPEG_TRIMS = (0, 3)           # clues dropped from each end of a run: exact first, then cautious
MIN_FLAT = 16                 # equal bytes in a row read as padding
MAX_MULTIPLE = 4096
MAX_HASHES = 8_000_000
MAX_STEP = 1 << 24            # longest period tried when the file shows no step
LIKELY_STEP = 1 << 20         # every period seen so far is shorter (longest: 1,022,554); searched first
MAX_SINGLE_WIDTH = 1 << 16    # widest boundary interval ever searched (one JPEG segment)
SINGLE_HASHES_PER_WORKER = 60_000_000   # roughly 100 s of hashing on each worker process
EXHAUST_HASHES_PER_WORKER = 60_000_000  # the same allowance for the search of periods shorter than the file
NATIVE_NAME = "bdve_hash.dll"           # optional C library doing the same hashing much faster
NATIVE_GAIN = (3, 12)                   # how much more it hashes in that time: portable code, SHA extensions
NATIVE_TASK_HASHES = 20_000_000         # work handed to one of its threads at a time (under a second)
EXHAUST_SAMPLES = 1024        # steps sampled to estimate that search before starting it
PARALLEL_HASHES = 4_000_000   # smaller searches stay in this process
TASK_HASHES = 1_500_000       # work handed to a worker process at a time
JPEG_STATES = 600_000         # decoding states remembered for later candidate walks to merge into
JPEG_EMBEDDED = 8             # embedded pictures (thumbnails) tried when a boundary lies in the metadata
IEND_CHUNK = b"\0\0\0\0IEND\xaeB`\x82"
_SOF_MARKERS = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_SEGMENT_MARKERS = frozenset(range(0xC0, 0xFF)) - frozenset(range(0xD0, 0xDA))   # all but RSTn, SOI, EOI
_STUFFING = frozenset({0x00, *range(0xD0, 0xD8)})      # what may follow 0xFF inside entropy-coded data
_NEXT_MARKER = re.compile(b"\xff[^\\x00\xd0-\xd7]", re.DOTALL)


class ImageError(ValueError):
    """The picture is damaged, or its BDVE profile cannot be proven."""


def detect(data, size, wrapped):
    """Return ``(format, key)`` when ``data`` starts with a PNG/JPEG signature.

    A ``wrapped`` file is tested under the key its first byte implies; a plain
    file uses key 0. Returns None for anything else (videos included).
    """
    if size < 16:
        return None
    head = bytes(data[:8])
    for name, signature in (("png", PNG_SIGNATURE), ("jpeg", JPEG_SIGNATURE)):
        key = head[0] ^ signature[0] if wrapped else 0
        if bytes(byte ^ key for byte in head[:len(signature)]) == signature:
            return name, key
    return None


def _chunk_type(kind):
    return len(kind) == 4 and all(65 <= byte <= 90 or 97 <= byte <= 122 for byte in kind)


class _TailFlips:
    """CRC-32 change caused by XOR-ing the last ``m`` bytes of a buffer with the key.

    CRC-32 is affine, so that change depends only on ``m``. Looking it up
    finds a boundary inside a chunk in linear time instead of trying every
    offset with a fresh checksum.
    """

    def __init__(self, key):
        self._key = bytes([key])
        self._flipped = self._plain = self._count = 0
        self._first, self._more, self._values = {0: 0}, {}, [0]

    def _extend(self, limit):
        while self._count < limit:
            self._flipped = zlib.crc32(self._key, self._flipped)
            self._plain = zlib.crc32(b"\0", self._plain)
            self._count += 1
            value = self._flipped ^ self._plain
            self._values.append(value)
            if value in self._first:
                self._more.setdefault(value, []).append(self._count)
            else:
                self._first[value] = self._count

    def lengths(self, delta, limit):
        if limit > MAX_SPLIT_CHUNK:
            return self._scan(delta, limit)
        self._extend(limit)
        found = [self._first[delta]] if delta in self._first else []
        return [m for m in found + self._more.get(delta, []) if m <= limit]

    def pairs(self, delta, limit):
        """All ``(m1, m2)``, ``m1 > m2``, where flipping bytes ``m1..m2`` from the end gives ``delta``.

        That is a stretch in the other state lying wholly inside the buffer:
        flip the last ``m1`` bytes, then flip the last ``m2`` back.
        """
        self._extend(limit)
        values, first, more, found = self._values, self._first, self._more, []
        for m2 in range(limit):
            wanted = delta ^ values[m2]
            if wanted in first:
                found += [(m1, m2) for m1 in [first[wanted]] + more.get(wanted, []) if m2 < m1 <= limit]
        return found

    def _scan(self, delta, limit):
        """Same answer for a large chunk, walking the values instead of storing them."""
        flipped = plain = 0
        found = [0] if delta == 0 else []
        key, crc32 = self._key, zlib.crc32
        for count in range(1, limit + 1):
            flipped, plain = crc32(key, flipped), crc32(b"\0", plain)
            if flipped ^ plain == delta:
                found.append(count)
        return found


def _png_chunk(view, flips, key, position, end, state, split):
    """Validate the chunk at ``position`` assuming it starts in ``state``.

    Returns ``(stop, kind, edges)`` or None. ``edges`` is empty for a chunk
    lying in one state. Otherwise each ``(low, high)`` says the state flips
    at an offset in ``(low, high]`` (one offset unless CRC-32 cannot separate
    candidates): one edge for a boundary inside the chunk, two for a short
    stretch of the other state lying wholly inside its data.
    """
    if position + 12 > end:
        return None
    length = int.from_bytes(view(position, position + 4, state), "big")
    stop = position + 12 + length
    if stop <= end:
        body = view(position + 4, stop, state)
        computed, stored = zlib.crc32(body[:-4]), int.from_bytes(body[-4:], "big")
        if computed == stored:
            return (stop, body[:4], ()) if _chunk_type(body[:4]) else None
        if split and length + 4 <= MAX_SCAN_CHUNK:
            spread = key * 0x01010101
            points = [stop - 4 - m for m in flips.lengths(computed ^ stored ^ spread, length + 4)]
            points += [stop - 4 + j for j in (1, 2, 3) if computed == stored ^ (spread >> (8 * j))]
            kinds = {}
            for point in points:
                kind = bytes(byte ^ key if position + 4 + index >= point else byte
                             for index, byte in enumerate(body[:4]))
                if _chunk_type(kind):
                    kinds[point] = kind
            if kinds:
                return stop, kinds[min(kinds)], ((min(kinds) - 1, max(kinds)),)
            if length + 4 <= MAX_PAIR_CHUNK and _chunk_type(body[:4]):
                # A stretch shorter than the chunk: in at ``first``, out at ``second``,
                # both after the type field and before the CRC field. Ambiguous
                # answers are dropped; the trailer hash still has the last word.
                inside = [(stop - 4 - m1, stop - 4 - m2) for m1, m2 in flips.pairs(computed ^ stored, length + 4)
                          if stop - 4 - m1 >= position + 8]
                if len(inside) == 1:
                    first, second = inside[0]
                    return stop, body[:4], ((first - 1, first), (second - 1, second))
    if split:
        for j in (1, 2, 3):     # boundary inside the 4-byte length field
            mixed = view(position, position + j, state) + view(position + j, position + 4, not state)
            stop = position + 12 + int.from_bytes(mixed, "big")
            if stop > end or stop - position > MAX_SPLIT_CHUNK:
                continue
            body = view(position + 4, stop, not state)
            if zlib.crc32(body[:-4]) == int.from_bytes(body[-4:], "big") and _chunk_type(body[:4]):
                return stop, body[:4], ((position + j - 1, position + j),)
    return None


def _png_resync(view, flips, key, data, table, position, end, state):
    """Find the next chunk start after one that cannot be validated.

    The chunk's own length field is trusted first (a chunk that validates
    must follow it); only then is the file searched for the next chunk that
    validates, which can also land inside a picture embedded in metadata.
    """
    def valid(start, split=False):
        return any(_png_chunk(view, flips, key, start, end, candidate, split) for candidate in (True, False))

    for candidate in ((True, False) if state is None else (state, not state)):
        stop = position + 12 + int.from_bytes(view(position, position + 4, candidate), "big")
        if stop + 12 <= end and valid(stop, True):
            return stop
    markers = [name.translate(table) if encrypted else name
               for name in (b"IDAT", b"IEND") for encrypted in (False, True)]
    cursors = [position + 8] * len(markers)
    for _ in range(4096):
        hits = [data.find(marker, cursor, end) for marker, cursor in zip(markers, cursors)]
        live = [(hit, index) for index, hit in enumerate(hits) if hit >= 0]
        if not live:
            return None
        hit, index = min(live)
        if hit - 4 > position and valid(hit - 4):
            return hit - 4
        cursors[index] = hit + 1
    return None


def _known_states(data, position, plain, key):
    """Per-byte states of ``data[position:]`` known to hold ``plain``, or None if any byte disagrees."""
    states = []
    for index, want in enumerate(plain):
        byte = data[position + index]
        if byte == want:
            states.append((position + index, False))
        elif byte == want ^ key:
            states.append((position + index, True))
        else:
            return None
    return states


def _png_header(view, data, key, position, end, template, state):
    """Read the header of a chunk whose CRC cannot be matched (short periods).

    A header equal to ``template`` (the previous header, as consecutive IDAT
    chunks are) proves the state of each of its 8 bytes. Otherwise a header
    read in one state is trusted when the header after it reads as a chunk
    too. Returns ``(stop, header, observations)`` or None.
    """
    def plausible(start):
        if start + 12 > end:
            return False
        if template is not None and _known_states(data, start, template, key) is not None:
            return True
        for encrypted in (True, False):
            header = view(start, start + 8, encrypted)
            if _chunk_type(header[4:]) and start + 12 + int.from_bytes(header[:4], "big") <= end:
                return True
        return False

    if position + 12 > end:
        return None
    if template is not None:
        states = _known_states(data, position, template, key)
        stop = position + 12 + int.from_bytes(template[:4], "big")
        if states is not None and stop <= end:
            return stop, template, states
    for encrypted in ((True, False) if state is None else (state, not state)):
        header = view(position, position + 8, encrypted)
        stop = position + 12 + int.from_bytes(header[:4], "big")
        if _chunk_type(header[4:]) and stop <= end and (stop == end or plausible(stop)):
            return stop, header, [(position, encrypted), (position + 7, encrypted)]
    # A boundary inside the header: an IDAT type proves its own bytes, and the
    # length is the one reading of its 4 bytes after which another IDAT or IEND follows.
    states = _known_states(data, position + 4, b"IDAT", key)
    if states is None:
        return None
    raw, found = bytes(data[position:position + 4]), []
    for mask in range(16):
        length = bytes(byte ^ key if mask >> index & 1 else byte for index, byte in enumerate(raw))
        stop = position + 12 + int.from_bytes(length, "big")
        if stop + 12 <= end and any(_known_states(data, stop + 4, kind, key) is not None
                                    for kind in (b"IDAT", b"IEND")):
            found.append((stop, length + b"IDAT"))
    if len(found) != 1:
        return None
    return found[0][0], found[0][1], states


def _png_scan(data, end, key, checkpoint):
    """Walk the chunk chain, collecting ``(offset, encrypted)`` states.

    Returns ``(proven, doubtful, whole)``. ``doubtful`` holds what a chunk
    with two boundaries inside it gives: among the millions of ways to place
    two boundaries in a chunk one can fit its CRC by chance (about one chunk
    in a hundred when the period is shorter than the chunks), so these are
    hints to try, not proof. ``whole`` is True when every chunk up to a final
    IEND validated, so the whole scramble map of the file is known.
    """
    table = bytes(value ^ key for value in range(256))

    def view(start, stop, encrypted):
        block = bytes(data[start:stop])
        return block.translate(table) if encrypted else block

    flips = _TailFlips(key)
    observations, doubtful = [(0, True), (7, True)], []
    position, state, splits = 8, True, 0
    complete, ended, template = True, False, None
    while position < end and not ended:
        checkpoint()
        found = began = None
        for candidate in ((True, False) if state is None else (state, not state)):
            found = _png_chunk(view, flips, key, position, end, candidate, False)
            if found:
                began = candidate
                break
        if not found and splits < EXACT_SPLITS:
            for candidate in ((True, False) if state is None else (state,)):
                found = _png_chunk(view, flips, key, position, end, candidate, True)
                if found:
                    began, splits = candidate, splits + 1
                    break
        if not found:
            complete = False
            header = _png_header(view, data, key, position, end, template, state)
            if header:
                stop, template, states = header
                observations += states
                position, state = stop, states[-1][1]
                continue
            position, state = _png_resync(view, flips, key, data, table, position, end, state), None
            template = None
            if position is None:
                break
            continue
        stop, kind, edges = found
        template = (stop - position - 12).to_bytes(4, "big") + kind
        observations.append((position, began))
        state, target = began, doubtful if len(edges) > 1 else observations
        for low, high in edges:
            target += [(low, state), (high, not state)]
            state = not state
        target.append((stop - 1, state))
        # An IEND before the end belongs to a picture embedded in metadata.
        position, ended = stop, kind == b"IEND" and stop == end
    if not complete and end >= 8 + len(IEND_CHUNK):
        observations += _known_states(data, end - len(IEND_CHUNK), IEND_CHUNK, key) or []
    return observations, doubtful, complete and ended


def _clue_pattern(key):
    """Regex for the bytes of entropy-coded data that prove their own state.

    There 0xFF is always followed by 0x00 or RSTn. A raw 0xFF with any other
    follower therefore cannot be a plain byte: it is scrambled (group 1).
    Likewise the scrambled image of 0xFF with such a follower must be plain.
    Followers that fit either reading are left out, so a clue holds whatever
    state the follower itself is in.
    """
    neutral = _STUFFING | {byte ^ key for byte in _STUFFING} | {0xFF, 0xFF ^ key}
    follower = b"(?=[^" + b"".join(re.escape(bytes([byte])) for byte in sorted(neutral)) + b"])"
    return re.compile(b"(\xff)" + follower + b"|" + re.escape(bytes([0xFF ^ key])) + follower, re.DOTALL)


def _jpeg_clues(data, start, stop, key):
    """``(offset, encrypted)`` for every clue in ``data[start:stop]``: proof wherever that is picture data."""
    return [(match.start(), match.group(1) is not None)
            for match in _clue_pattern(key).finditer(data, start, stop)]


def _jpeg_runs(data, start, stop, key, checkpoint):
    """Find stretches of ``data[start:stop]`` whose byte stuffing points to one state.

    Outside the picture data clues contradict each other, except inside a
    picture embedded there (a thumbnail), so only long unbroken runs of
    agreeing clues count. Returns ``[(encrypted, [offsets])]``.
    """
    runs = []
    for index, (offset, encrypted) in enumerate(_jpeg_clues(data, start, stop, key)):
        if index % 4096 == 0:
            checkpoint()
        if runs and runs[-1][0] == encrypted:
            runs[-1][1].append(offset)
        else:
            runs.append((encrypted, [offset]))
    return [run for run in runs if len(run[1]) >= MIN_RUN]


def _run_observations(runs, trim):
    """Turn clean runs into ``(offset, encrypted)`` hints.

    A marker between two scans looks like one clue for the wrong state. It is
    harmless inside a run but can stretch a run's end past a real boundary,
    so ``trim`` drops that many clues from both ends of every run.
    """
    return [(offset, encrypted) for encrypted, offsets in runs
            for offset in offsets[trim:len(offsets) - trim]]


def _flat_runs(data, start, stop, key):
    """Hints from padding: a long run of zero bytes is plain, a long run of the key byte is scrambled zeros.

    Likely, not certain - a picture may hold a run of its own key byte.
    """
    pattern = re.compile(b"(\\x00{%d,})|(?:%s){%d,}" % (MIN_FLAT, re.escape(bytes([key])), MIN_FLAT))
    observations = []
    for match in pattern.finditer(data, start, stop):
        encrypted = match.group(1) is None
        observations += [(match.start(), encrypted), (match.end() - 1, encrypted)]
    return observations


def _jpeg_chain(data, end, key):
    """Follow the segment headers from the SOI to the first scan, whatever state each is in.

    A header (0xFF, marker, 2-byte length) is read in the state its first
    byte shows - with the state changing inside it when only that fits - and
    is trusted when another header begins where it ends. Returns
    ``(scan start, single, observations, segments)`` or None when the chain
    breaks. ``single`` is True for a baseline picture whose first scan holds
    every colour component: that scan then runs to the closing EOI, so each
    stuffing clue after ``scan start`` is proof. ``segments`` lists
    ``(offset, marker, length)`` of every header.
    """
    def begins_segment(position):
        if position + 4 > end:
            return False
        first, second = data[position], data[position + 1]
        return first in (0xFF, 0xFF ^ key) and any(
            byte in _SEGMENT_MARKERS or byte == 0xFF for byte in (second, second ^ key))

    position, observations, segments, frame = 2, [], [], None
    for _ in range(4096):
        if position + 4 > end or data[position] not in (0xFF, 0xFF ^ key):
            return None
        first = data[position] != 0xFF
        for flip in (4, 3, 2, 1):               # the state changes at this byte of the header, or not at all
            states = [first] * flip + [not first] * (4 - flip)
            head = bytes(data[position + index] ^ (key if states[index] else 0) for index in range(4))
            marker, length = head[1], int.from_bytes(head[2:], "big")
            if marker == 0xFF and flip == 4:    # a fill byte before the marker
                break
            if marker not in _SEGMENT_MARKERS or length < 2 or position + 4 + length > end:
                continue
            stop = position + 2 + length
            if marker == 0xDA:
                counts = (data[position + 4], data[position + 4] ^ key) if length >= 6 else ()
                if any(1 <= count <= 4 and length == 6 + 2 * count for count in counts):
                    break
            elif begins_segment(stop):
                break
        else:
            return None
        if marker == 0xFF:
            observations.append((position, first))
            position += 1
            continue
        observations += [(position + index, states[index]) for index in range(4)]
        segments.append((position, marker, length))
        mask = key if states[3] else 0
        if marker in _SOF_MARKERS:
            frame = data[position + 9] ^ mask if marker in (0xC0, 0xC1) and length >= 8 else None
        elif marker == 0xDA:
            count = data[position + 4] ^ mask
            return stop, frame is not None and count == frame and count in (1, 3, 4), observations, segments
        position = stop
    return None


def _jpeg_structure(plain, size):
    """Map a plain JPEG: ``(offsets of every marker and length byte, entropy-coded ranges, end of picture)``.

    Raises ImageError unless segments and scans follow one another without a
    gap from the SOI to an EOI.
    """
    if bytes(plain[:2]) != JPEG_SIGNATURE[:2]:
        raise ImageError("Không phải ảnh JPEG.")
    chain, scans, position = [0, 1], [], 2
    while True:
        if position + 2 > size or plain[position] != 0xFF:
            raise ImageError("Cấu trúc ảnh JPEG không hợp lệ hoặc bị cắt cụt.")
        marker = plain[position + 1]
        if marker == 0xFF:          # fill byte before a marker
            chain.append(position)
            position += 1
            continue
        if marker == 0xD9:
            if not scans:
                raise ImageError("Ảnh JPEG không có dữ liệu hình.")
            return chain + [position, position + 1], scans, position + 2
        if marker not in _SEGMENT_MARKERS:
            raise ImageError("Cấu trúc ảnh JPEG không hợp lệ.")
        length = int.from_bytes(plain[position + 2:position + 4], "big")
        if length < 2 or position + 2 + length > size:
            raise ImageError("Ảnh JPEG bị cắt cụt.")
        chain += range(position, position + 4)
        position += 2 + length
        if marker == 0xDA:
            found = _NEXT_MARKER.search(plain, position, size)
            if found is None:
                raise ImageError("Ảnh JPEG thiếu phần kết thúc.")
            scans.append((position, found.start()))
            position = found.start()


def _jpeg_evidence(data, end, key, checkpoint):
    """Collect what a wrapped JPEG shows about its states.

    Returns ``(attempts, proven)``: observation lists from the most to the
    least trusting, the last being ``proven`` - only what cannot be otherwise
    (segment headers, the closing EOI, clues inside the picture data).
    """
    closing = []
    for offset, byte in ((end - 2, 0xFF), (end - 1, 0xD9)):
        if data[offset] == byte ^ key:
            closing.append((offset, True))
        elif data[offset] == byte:
            closing.append((offset, False))
    chain = _jpeg_chain(data, end, key)
    if chain is None or len(closing) != 2:
        # Nothing says where the picture data lies: only long runs of agreeing clues are believed.
        proven = [(0, True), (2, True)] + (closing if len(closing) == 2 else [])
        runs = _jpeg_runs(data, 0, end - 2, key, checkpoint)
        return [proven + _run_observations(runs, trim) for trim in JPEG_TRIMS] + [proven], proven
    scan, single, proven, _ = chain
    proven = [(0, True), (1, True)] + proven + closing
    runs = _jpeg_runs(data, 2, scan, key, checkpoint)
    if single:
        proven += _jpeg_clues(data, scan, end - 2, key)
    else:
        runs += _jpeg_runs(data, scan, end - 2, key, checkpoint)
    hints = _flat_runs(data, 2, scan, key)
    attempts = []
    for observations in [proven + hints + _run_observations(runs, trim) for trim in JPEG_TRIMS] + [proven]:
        if not any(set(observations) == set(earlier) for earlier in attempts):
            attempts.append(observations)
    return attempts, proven


def _solve(observations, key, target, checkpoint):
    """Return the ``(step, length)`` profile matching the trailer hash, or None.

    Wherever a raw offset is followed by an encrypted one a multiple of
    ``step`` lies between them; the narrowest such gap lists the candidates,
    every other observation prunes them, and SHA-256 decides.
    """
    ordered = sorted(set(observations))
    gaps = [(b - a, a, b) for (a, first), (b, second) in zip(ordered, ordered[1:]) if not first and second]
    if not gaps:
        return None
    _, low_edge, high_edge = min(gaps)
    changes = []
    for index in range(1, len(ordered)):
        if ordered[index][1] != ordered[index - 1][1]:
            changes += ordered[index - 1:index + 1]
    scrambled = [offset for offset, encrypted in ordered if encrypted]
    plain = [offset for offset, encrypted in ordered if not encrypted]
    quick = list(dict.fromkeys(changes))[:64]       # the observations next to a change rule out most steps
    suffix, hashes, end = bytes([key]), 0, ordered[-1][0] + 1
    for multiple in range(1, MAX_MULTIPLE + 1):
        checkpoint()
        if high_edge // multiple < 2:
            break
        for step in range(low_edge // multiple + 1, high_edge // multiple + 1):
            low, high = 1, step
            for offset, encrypted in quick:
                remainder = offset % step
                if encrypted:
                    low = max(low, remainder + 1)
                else:
                    high = min(high, remainder)
                if low > high:
                    break
            if low > high:
                continue
            low, high = _feasible(step, end, scrambled, plain)
            if low > high:
                continue
            prefix = step.to_bytes(4, "big")
            for length in range(low, high + 1):
                hashes += 1
                if hashes % 4096 == 0:
                    checkpoint()
                    if hashes > MAX_HASHES:
                        return None
                if hashlib.sha256(prefix + length.to_bytes(4, "big") + suffix).digest() == target:
                    return reference.CryptorParams(step, length, key)
    return None


def _huffman_lookup(counts, symbols):
    """16-bit lookup tables ``(code lengths, symbols)`` for one JPEG Huffman table; 0 length = invalid code."""
    lengths, values = bytearray(65536), bytearray(65536)
    code = index = 0
    for size in range(1, 17):
        for _ in range(counts[size - 1]):
            if index >= len(symbols) or code >= 1 << size:
                return None
            start, span = code << (16 - size), 1 << (16 - size)
            lengths[start:start + span] = bytes([size]) * span
            values[start:start + span] = bytes([symbols[index]]) * span
            code, index = code + 1, index + 1
        code <<= 1
    return lengths, values


def _jpeg_layout(head):
    """``(scan start, [(dc, ac) table per block of an MCU], MCU count, restart interval)`` of a
    baseline JPEG read from plain ``head``, or None for anything else (progressive, arithmetic,
    a first scan that does not interleave a colour picture, damaged headers)."""
    tables, frame, restart, position = {}, None, 0, 2
    while True:
        if position + 4 > len(head) or head[position] != 0xFF:
            return None
        marker = head[position + 1]
        if marker == 0xFF:
            position += 1
            continue
        length = int.from_bytes(head[position + 2:position + 4], "big")
        body = bytes(head[position + 4:position + 2 + length])
        if length < 2 or len(body) != length - 2:
            return None
        if marker in (0xC0, 0xC1) and len(body) >= 6:
            count = body[5]
            sampling = {body[6 + 3 * i]: (body[7 + 3 * i] >> 4, body[7 + 3 * i] & 15) for i in range(count)}
            frame = (int.from_bytes(body[3:5], "big"), int.from_bytes(body[1:3], "big"), sampling)
        elif marker in _SOF_MARKERS:
            return None
        elif marker == 0xC4:
            cursor = 0
            while cursor + 17 <= len(body):
                counts = body[cursor + 1:cursor + 17]
                lookup = _huffman_lookup(counts, body[cursor + 17:cursor + 17 + sum(counts)])
                if lookup is None:
                    return None
                tables[body[cursor]] = lookup
                cursor += 17 + sum(counts)
        elif marker == 0xDD and len(body) >= 2:
            restart = int.from_bytes(body[:2], "big")
        elif marker == 0xDA:
            if frame is None or not body:
                return None
            width, height, sampling = frame
            count = body[0]
            if count == 1 and len(sampling) > 1:
                return None
            hmax = max(h for h, v in sampling.values()) if count > 1 else 1
            vmax = max(v for h, v in sampling.values()) if count > 1 else 1
            blocks = []
            for i in range(count):
                ident, selector = body[1 + 2 * i], body[2 + 2 * i]
                dc, ac = tables.get(selector >> 4), tables.get(0x10 | selector & 15)
                if ident not in sampling or dc is None or ac is None:
                    return None
                h, v = sampling[ident] if count > 1 else (1, 1)
                blocks += [(dc, ac)] * (h * v)
            mcus = -(-width // (8 * hmax)) * -(-height // (8 * vmax))
            return position + 2 + length, blocks, mcus, restart
        position += 2 + length


def _jpeg_walk(buf, layout, state, limit, marks=None, shared=None, seen=None, ends=None):
    """Huffman-decode the first scan of ``buf`` from ``state`` without computing pixels.

    ``state`` is ``(offset, bits, bit count, padding bits, MCU index)``. Returns
    ``(word, offset, met, blocks)``: "error" at the first impossible code,
    "limit" on reaching ``limit``, "end" when the last MCU ends exactly where
    the data does. ``marks`` collects the state at the start of every MCU.

    With ``seen`` (a candidate walk) decoding goes on past the last MCU until
    the data runs out; ``blocks`` is then the block count reached there (None
    after an impossible code). From offset ``shared`` on every candidate
    decodes the same bytes, so two walks at the same bit before the same kind
    of block go on identically: ``seen`` maps such a state to the walk that
    first came there and its block number then, ``ends`` lists the ``blocks``
    of every finished walk, and reaching a state of an earlier walk settles
    this one (``met`` True) by the block count it would end with.
    """
    _, blocks, mcus, restart = layout
    per_mcu = len(blocks)
    total = mcus * per_mcu
    i, acc, nbits, pad, mcu = state
    number = mcu * per_mcu
    size = len(buf)
    cycle = per_mcu * restart if restart else per_mcu     # blocks after which the decoder is in the same position
    ident = len(ends) if seen is not None else 0

    def fill():
        nonlocal i, acc, nbits, pad
        while nbits < 32:
            if not pad and i < size:
                byte = buf[i]
                if byte != 0xFF:
                    i += 1
                elif i + 1 < size and buf[i + 1] == 0:
                    i += 2
                else:
                    pad = 8         # a marker: real data ends here
                    acc, nbits = acc << 8, nbits + 8
                    continue
                acc, nbits = ((acc << 8) | byte) & 0xFFFFFFFFFF, nbits + 8
            else:
                acc, nbits, pad = (acc << 8) & 0xFFFFFFFFFF, nbits + 8, pad + 8

    while seen is not None or number < total:
        index = number % per_mcu
        if index == 0:
            mcu = number // per_mcu
            if restart and mcu and mcu % restart == 0:
                fill()
                if not pad or nbits - pad >= 8 or buf[i:i + 2] != bytes([0xFF, 0xD0 + (mcu // restart - 1) % 8]):
                    return "error", i, False, None
                i, acc, nbits, pad = i + 2, 0, 0, 0
            if marks is not None:
                marks.append((i, acc, nbits, pad, mcu))
            if i >= limit:
                return "limit", i, False, None
        if nbits < 27:
            fill()
        if seen is not None:
            real = nbits - pad
            if pad and real < 8 and (acc >> pad) & ((1 << real) - 1) == (1 << real) - 1:
                # only the 1-bits padding the last byte are left: the data ends on this block boundary
                return ("end" if number == total else "error"), i, False, number
            if not pad and i - 6 > shared:
                where = i                       # the byte holding the next unread bit
                for _ in range((nbits + 7) // 8):
                    where -= 1
                    if buf[where] == 0 and buf[where - 1] == 0xFF:
                        where -= 1
                if where >= shared:
                    place = ((where << 3 | nbits % 8) * cycle) + number % cycle
                    other = seen.get(place)
                    if other is None:
                        if len(seen) < JPEG_STATES:
                            seen[place] = (ident, number)
                    elif other[0] != ident:
                        ended = ends[other[0]]
                        final = None if ended is None else ended + number - other[1]
                        return ("end" if final == total else "error"), i, True, final
        (dc_lengths, dc_values), (ac_lengths, ac_values) = blocks[index]
        peek = (acc >> (nbits - 16)) & 0xFFFF
        size_ = dc_lengths[peek]
        magnitude = dc_values[peek]
        if not size_ or magnitude > 11:
            return "error", i, False, None
        nbits -= size_ + magnitude
        k = 1
        while k < 64:
            if nbits < 27:
                fill()
            peek = (acc >> (nbits - 16)) & 0xFFFF
            size_ = ac_lengths[peek]
            if not size_:
                return "error", i, False, None
            symbol = ac_values[peek]
            run, magnitude = symbol >> 4, symbol & 15
            if magnitude:
                k += run
                if k > 63 or magnitude > 10:
                    return "error", i, False, None
                nbits -= size_ + magnitude
                k += 1
            elif run == 15:
                nbits -= size_
                k += 16
                if k > 63:
                    return "error", i, False, None
            else:
                nbits -= size_
                break
        if pad and nbits < pad:         # ran into the padding: the data ended inside a block
            return "error", i, False, None
        number += 1
    fill()
    return ("end" if pad and nbits - pad < 8 else "error"), i, False, number


def _jpeg_boundaries(data, end, key, low_edge, high_edge, checkpoint):
    """Narrow where the scramble ends inside entropy-coded data, by decoding.

    The scrambled reading decodes cleanly up to the true boundary and breaks
    after it. A candidate boundary passes only when the whole scan then
    decodes to exactly the picture's block count and ends where the data
    ends; walks that merge into an earlier one inherit its ending, which
    keeps each try short. Returns the passing offsets in
    ``(low_edge, high_edge]``, or None when the picture cannot be judged.
    """
    raw = bytes(data[:end])
    scrambled = raw.translate(bytes(value ^ key for value in range(256)))
    # The picture itself, then pictures embedded in its metadata (thumbnails), nearest first.
    starts, cursor = [0], high_edge
    while len(starts) <= JPEG_EMBEDDED:
        cursor = scrambled.rfind(JPEG_SIGNATURE, 2, cursor)
        if cursor < 0:
            break
        starts.append(cursor)
    for start in starts:
        checkpoint()
        found = _jpeg_narrow(scrambled[start:] if start else scrambled, raw[start:] if start else raw,
                             low_edge - start, high_edge - start, checkpoint)
        if found:
            return [start + boundary for boundary in found]
    return _jumbf_boundaries(data, end, key, raw, scrambled, low_edge, high_edge, checkpoint)


def _jumbf_boundaries(data, end, key, raw, scrambled, low_edge, high_edge, checkpoint):
    """:func:`_jpeg_boundaries` for a picture inside a JUMBF box that is split over APP11 segments.

    C2PA metadata of AI pictures is such a box, and its claim thumbnail can be
    longer than one 64 KB segment. Every segment repeats a 20-byte header, so
    the payloads are joined first; a boundary found in the joined bytes is
    mapped back to the file (to every offset of a header when it falls
    between two payloads).
    """
    chain = _jpeg_chain(data, end, key)
    if chain is None:
        return None
    pieces, total = [], 0           # (offset in the joined bytes, offset in the file, size)
    for position, marker, length in chain[3]:
        if marker == 0xEB and length > 18 and b"JP" in (raw[position + 4:position + 6],
                                                        scrambled[position + 4:position + 6]):
            skip = 20 if pieces else 12
            pieces.append((total, position + skip, position + 2 + length - (position + skip)))
            total += pieces[-1][2]
    if len(pieces) < 2:
        return None

    def joined(offset):             # how many joined bytes lie before this file offset
        for index, start, size in pieces:
            if offset < start + size:
                return index + max(0, offset - start)
        return total

    low, high = joined(low_edge + 1) - 1, joined(high_edge)
    if low >= high:
        return None
    readings = [b"".join(block[start:start + size] for _, start, size in pieces) for block in (scrambled, raw)]
    starts, cursor = [], high
    while len(starts) < JPEG_EMBEDDED:
        cursor = readings[0].rfind(JPEG_SIGNATURE, 0, cursor)
        if cursor < 0:
            break
        starts.append(cursor)
    for begin in starts:
        checkpoint()
        found = _jpeg_narrow(readings[0][begin:], readings[1][begin:], low - begin, high - begin, checkpoint)
        if not found:
            continue
        offsets = set()
        for boundary in found:
            boundary += begin
            for number, (index, start, size) in enumerate(pieces):
                if index < boundary < index + size:
                    offsets.add(start + boundary - index)
                elif boundary == index and number:      # between two payloads: anywhere in the header
                    before = pieces[number - 1]
                    offsets.update(range(before[1] + before[2], start + 1))
        return sorted(offset for offset in offsets if low_edge < offset <= high_edge)
    return None


def _jpeg_narrow(scrambled, raw, low_edge, high_edge, checkpoint):
    """:func:`_jpeg_boundaries` for one picture: both readings of the bytes from its SOI on."""
    end = len(raw)
    layout = _jpeg_layout(scrambled)
    if layout is None:
        return None
    # Its header reads as scrambled up to the scan, so the boundary lies in the picture data or later.
    low_edge = max(low_edge, layout[0] - 1)
    if low_edge >= high_edge:
        return None
    marks = []
    status, failed, _, _ = _jpeg_walk(scrambled, layout, (layout[0], 0, 0, 0, 0), end, marks)
    if status != "error" or failed <= low_edge:
        return None
    offsets, seen, ends, found = [mark[0] for mark in marks], {}, [], []
    for boundary in range(min(high_edge, failed), low_edge, -1):
        checkpoint()
        state = marks[bisect.bisect_right(offsets, boundary) - 1]
        status, _, _, ended = _jpeg_walk(scrambled[:boundary] + raw[boundary:], layout, state, end + 1,
                                         shared=high_edge, seen=seen, ends=ends)
        ends.append(ended)
        if status == "end":
            found.append(boundary)
    return found


def _hash_steps(task):
    """Worker: the ``(step, length)`` in ``[first, last] x lengths`` whose parameter hash is ``target``, or None."""
    first, last, lengths, key, target = task
    _full_speed()
    suffixes = [(length, length.to_bytes(4, "big") + bytes([key])) for length in lengths]
    sha256 = hashlib.sha256
    for step in range(first, last + 1):
        base = sha256(step.to_bytes(4, "big"))
        for length, suffix in suffixes:
            digest = base.copy()
            digest.update(suffix)
            if digest.digest() == target:
                return step, length
    return None


def _workers():
    return max(1, min(61, (os.cpu_count() or 1) - 1))     # 61: the Windows process-pool limit


_unthrottled = []


def _full_speed():
    """Ask Windows not to throttle this process while it hashes.

    A process that keeps the CPU busy without being the window in front is
    moved to the efficiency cores (about a third of the speed on a hybrid
    CPU), which is exactly what a long search looks like. Failure is ignored.
    """
    if _unthrottled or os.name != "nt":
        return
    _unthrottled.append(True)
    try:
        import ctypes
        from ctypes import wintypes

        class Throttling(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        state = Throttling(1, 1, 0)         # execution-speed throttling: controlled by us, switched off
        kernel.SetProcessInformation(kernel.GetCurrentProcess(), 4, ctypes.byref(state), ctypes.sizeof(state))
    except Exception:
        pass


_native_library = []        # [library or None] once loading was tried


def _native():
    """The optional hashing library, or None when it is absent, cannot load or fails its self-test.

    It sits beside the program (in the bundle of a packaged build, in
    ``native/`` of a source tree). Everything it does the Python code below
    does too, only slower, so any problem with it simply means None.
    Set VIDEOFIX_NO_NATIVE to keep it off.
    """
    if _native_library:
        return _native_library[0]
    library = None
    try:
        if not os.environ.get("VIDEOFIX_NO_NATIVE"):
            import ctypes
            here = os.path.dirname(os.path.abspath(__file__))
            folders = [getattr(sys, "_MEIPASS", None), here, os.path.join(os.path.dirname(here), "native")]
            found = next((os.path.join(folder, NATIVE_NAME) for folder in folders
                          if folder and os.path.isfile(os.path.join(folder, NATIVE_NAME))), None)
            if found:
                library = ctypes.CDLL(found)
                number, text = ctypes.c_uint32, ctypes.c_char_p
                library.bdve_fast.restype = ctypes.c_int
                library.bdve_digest.argtypes, library.bdve_digest.restype = [number, number, number, ctypes.c_int, text], None
                library.bdve_search.argtypes = [number, number, ctypes.POINTER(number), number, number, text,
                                                ctypes.POINTER(number), ctypes.POINTER(ctypes.c_int32)]
                library.bdve_search.restype = ctypes.c_int
                library.bdve_range.argtypes, library.bdve_range.restype = [number, number, number, number, text], number
                out = ctypes.create_string_buffer(32)
                for mode in (0, 1, 2) if library.bdve_fast() else (0, 1):
                    for step, length, key in ((1, 1, 1), (1_022_554, 311_610, 0xA1), (0xFFFFFFFF, 0x80000001, 255),
                                              (495_499, 179_516, 0), (7, 0xFFFFFFFE, 0x80)):
                        library.bdve_digest(step, length, key, mode, out)
                        if out.raw != reference.param_sha256(step, length, key):
                            raise ValueError("native hash differs")
    except Exception:       # a missing or broken helper must never stop a repair
        library = None
    _native_library.append(library)
    return library


def _allowance(hashes_per_worker):
    """Hashes a search may spend: the same time whether the fast library is there or not."""
    library = _native()
    gain = 1 if library is None else NATIVE_GAIN[1 if library.bdve_fast() else 0]
    return hashes_per_worker * _workers() * gain


def _search_native(library, first, last, lengths, key, target, checkpoint, report):
    """:func:`_search_steps` on threads of the hashing library (it runs without the interpreter lock)."""
    import ctypes
    table = (ctypes.c_uint32 * len(lengths))(*lengths)
    stop = ctypes.c_int32(0)
    per_task = max(1, NATIVE_TASK_HASHES // len(lengths))
    tasks = [(start, min(start + per_task - 1, last)) for start in range(first, last + 1, per_task)]
    results = []

    def search(task):
        found = (ctypes.c_uint32 * 2)()
        if library.bdve_search(task[0], task[1], table, len(lengths), key, target, found, ctypes.byref(stop)) == 1:
            return found[0], found[1]
        return None

    def each(found):
        results.append(found)
        report(len(results) * per_task)
        return found is not None

    try:
        workers = min(_workers(), len(tasks))
        return results[-1] if _pooled(search, tasks, workers, checkpoint, each, threads=True) else None
    finally:
        stop.value = 1          # calls still running return at once


def _search_steps(first, last, lengths, key, target, checkpoint, report):
    """Try every step in ``[first, last]`` with every length, on all CPU cores when the work is large.

    ``report(done)`` gets the number of steps finished so far. Returns
    ``(step, length)`` or None. Cancelling through ``checkpoint`` drops the
    queued work; a worker finishes at most its current task (about a second).
    """
    if last < first:
        return None
    library = _native()
    if library is not None:
        return _search_native(library, first, last, list(lengths), key, target, checkpoint, report)
    per_task = max(1, TASK_HASHES // len(lengths))
    tasks = [(start, min(start + per_task - 1, last), lengths, key, target)
             for start in range(first, last + 1, per_task)]
    workers = _workers()
    if workers == 1 or (last - first + 1) * len(lengths) <= PARALLEL_HASHES:
        for done, task in enumerate(tasks):
            checkpoint()
            found = _hash_steps(task)
            if found:
                return found
            report((done + 1) * per_task)
        return None
    results = []

    def each(found):
        results.append(found)
        report(len(results) * per_task)
        return found is not None

    return results[-1] if _pooled(_hash_steps, tasks, min(workers, len(tasks)), checkpoint, each) else None


def _pooled(worker, tasks, workers, checkpoint, each, initializer=None, initargs=(), threads=False):
    """Run ``worker`` over ``tasks`` in ``workers`` processes (or threads), passing every result to ``each``.

    Stops early (returning True) once ``each`` returns True. Only a few tasks
    are handed out at a time, so stopping or cancelling through
    ``checkpoint`` leaves little work running.
    """
    _full_speed()
    if threads:
        pool = futures.ThreadPoolExecutor(max_workers=workers)
    else:
        pool = futures.ProcessPoolExecutor(max_workers=workers, initializer=initializer, initargs=initargs)
    queued = iter(tasks)
    try:
        pending = set()
        while True:
            for task in queued:
                pending.add(pool.submit(worker, task))
                if len(pending) >= 2 * workers:
                    break
            if not pending:
                return False
            checkpoint()
            ready, pending = futures.wait(pending, timeout=0.2, return_when=futures.FIRST_COMPLETED)
            for future in ready:
                if each(future.result()):
                    return True
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


_evidence = None        # ``(end, scrambled offsets, plain offsets, key, target)`` of the search in progress


def _set_evidence(*evidence):
    global _evidence
    _evidence = evidence


def _feasible(step, end, scrambled, plain):
    """Lengths ``(low, high)`` under which every proven offset has its state for this ``step``.

    None fit when ``low > high``. With no plain offset proven ``high`` stops
    at ``step - 1``: a profile that leaves nothing plain is no candidate.
    """
    low, high = 1, step if plain else step - 1
    if step * (len(scrambled) + len(plain)) < end:      # more periods than proven offsets: take each offset
        for offset in scrambled:
            remainder = offset % step
            if remainder >= low:
                low = remainder + 1
                if low > high:
                    return low, high
        for offset in plain:
            remainder = offset % step
            if remainder < high:
                high = remainder
                if low > high:
                    break
        return low, high
    find, count, base = bisect.bisect_left, len(plain), 0
    while base < end and low <= high:
        limit = base + step
        index = find(scrambled, limit) - 1          # the last scrambled offset of this period
        if index >= 0 and scrambled[index] - base >= low:
            low = scrambled[index] - base + 1
        if count:
            index = find(plain, base)               # and its first plain one
            if index < count and plain[index] - base < high:
                high = plain[index] - base
        base = limit
    return low, high


def _exhaust_steps(task):
    """Worker: hash every profile with a step in ``[first, last]`` that fits the evidence.

    Returns ``(profile or None, hashes)``; stops once ``hashes`` passes ``allow``.
    """
    first, last, allow = task
    end, scrambled, plain, key, target = _evidence
    _full_speed()
    suffix, sha256, hashes, library = bytes([key]), hashlib.sha256, 0, _native()
    for step in range(first, last + 1):
        low, high = _feasible(step, end, scrambled, plain)
        if low > high:
            continue
        hashes += high - low + 1
        if hashes > allow:
            break
        if library is not None:
            length = library.bdve_range(step, low, high, key, target)
            if length:
                return (step, length), hashes
            continue
        base = sha256(step.to_bytes(4, "big"))
        for length in range(low, high + 1):
            digest = base.copy()
            digest.update(length.to_bytes(4, "big") + suffix)
            if digest.digest() == target:
                return (step, length), hashes
    return None, hashes


def _exhaust(observations, end, key, target, checkpoint, report=None):
    """Hash every profile whose period is shorter than the file and fits the proven states.

    Returns ``(CryptorParams or None, complete)``. ``complete`` is True when
    all of them were tried, so that None then means: no period boundary lies
    inside the file. The search is not started (``complete`` False) when the
    evidence is too thin to finish within the hash allowance.
    """
    scrambled = sorted({offset for offset, encrypted in observations if encrypted})
    plain = sorted({offset for offset, encrypted in observations if not encrypted})
    last = min(end - 1, MAX_STEP)
    if last < 2:
        return None, last == end - 1
    workers = _workers()
    allow = _allowance(EXHAUST_HASHES_PER_WORKER)
    count = last - 1
    stride = max(1, count // EXHAUST_SAMPLES)
    sample = range(2 + (stride // 3), last + 1, stride)
    widths = [max(0, high - low + 1) for low, high in (_feasible(step, end, scrambled, plain) for step in sample)]
    estimate = sum(widths) * count // len(widths)
    if estimate > allow:
        return None, False
    span = max(16, min(8192, count // (workers * 8)))
    tasks = [(first, min(first + span - 1, last), allow) for first in range(2, last + 1, span)]
    state = {"found": None, "hashes": 0, "done": 0}

    def each(result):
        state["found"], state["hashes"], state["done"] = result[0], state["hashes"] + result[1], state["done"] + 1
        if report:
            report(state["done"] / len(tasks))
        return result[0] is not None or state["hashes"] > allow

    evidence = (end, scrambled, plain, key, target)
    if workers == 1 or estimate <= PARALLEL_HASHES:
        _set_evidence(*evidence)
        try:
            for task in tasks:
                checkpoint()
                if each(_exhaust_steps(task)):
                    break
        finally:
            _set_evidence()
    else:
        _pooled(_exhaust_steps, tasks, min(workers, len(tasks)), checkpoint, each, _set_evidence, evidence)
    if state["found"]:
        return reference.CryptorParams(state["found"][0], state["found"][1], key), False
    return None, state["hashes"] <= allow and last == end - 1


def _solve_single(observations, key, target, checkpoint, budget, lengths=None, report=None, searched=None):
    """Like :func:`_solve` for a file whose only boundary leaves the scrambled state.

    No step lies between observations then, so steps up to MAX_STEP are
    tried, the shortest first (up to LIKELY_STEP before the rest), for every
    length the boundary allows (only ``lengths``, when given). ``budget`` is
    a one-item list of hashes still allowed, shared between calls; ``report``
    gets the fraction of that budget used. Lengths in the set ``searched``
    were already tried past the last observation and are skipped there;
    lengths this call covers there are added to it. Returns CryptorParams or None.
    """
    ordered = sorted(set(observations))
    changes = [(a, b) for (a, first), (b, second) in zip(ordered, ordered[1:]) if first != second]
    if len(changes) != 1 or not ordered[0][1] or ordered[-1][1]:
        return None
    low_edge, high_edge = changes[0]
    if lengths is None:
        # Every length the two observations allow: worth it only if the likely steps fit in the allowance.
        width = high_edge - low_edge
        if width > MAX_SINGLE_WIDTH or width * max(1, LIKELY_STEP - ordered[-1][0]) > budget[0]:
            return None
        lengths = range(low_edge + 1, high_edge + 1)
    lengths = sorted(length for length in lengths if low_edge < length <= high_edge)
    if not lengths:
        return None
    low_edge, high_edge = lengths[0] - 1, lengths[-1]
    wanted = set(lengths)
    scrambled = [offset for offset, encrypted in ordered if encrypted]
    plain = [offset for offset, encrypted in ordered if not encrypted]
    farthest = ordered[-1][0]
    suffixes = [length.to_bytes(4, "big") + bytes([key]) for length in range(low_edge + 1, high_edge + 1)]
    total = budget[0]
    for step in range(low_edge + 2, min(farthest, MAX_STEP) + 1):
        # Up to the last observation each step is pruned by the proven states.
        if step % 1024 == 0:
            checkpoint()
        if (farthest % step) <= low_edge:       # the last plain offset would be scrambled
            continue
        low, high = _feasible(step, farthest + 1, scrambled, plain)
        low, high = max(low, low_edge + 1), min(high, high_edge, step - 1)
        if low > high:
            continue
        candidates = range(low, high + 1) if len(wanted) == high_edge - low_edge else \
            [length for length in lengths if low <= length <= high]
        budget[0] -= len(candidates)
        if budget[0] < 0:
            return None
        base = hashlib.sha256(step.to_bytes(4, "big"))
        for length in candidates:
            digest = base.copy()
            digest.update(suffixes[length - low_edge - 1])
            if digest.digest() == target:
                return reference.CryptorParams(step, length, key)
    # Past it every step allows every length: plain brute force, on all cores.
    searched = set() if searched is None else searched
    lengths = [length for length in lengths if length not in searched]
    first = max(low_edge + 2, farthest + 1, high_edge + 1)
    if not lengths:
        return None
    for start, stop in ((first, min(LIKELY_STEP, MAX_STEP)), (max(first, LIKELY_STEP + 1), MAX_STEP)):
        if stop < start:
            continue
        steps = min(stop - start + 1, budget[0] // len(lengths))
        if steps <= 0:
            return None
        before = budget[0]

        def progress(done, before=before):
            if report and total > 0:
                report(min(1.0, (total - before + min(done, steps) * len(lengths)) / total))

        found = _search_steps(start, start + steps - 1, lengths, key, target, checkpoint, progress)
        budget[0] -= steps * len(lengths)
        if found:
            return reference.CryptorParams(found[0], found[1], key)
        if steps < stop - start + 1:
            return None
    searched.update(lengths)
    return None


def _changes(observations):
    """``(low, high, state after)`` for every pair of neighbouring observations in different states."""
    ordered = sorted(set(observations))
    return [(a, b, second) for (a, first), (b, second) in zip(ordered, ordered[1:]) if first != second]


def _jpeg_whole(data, end, key, target, log, checkpoint, report):
    """Settle a JPEG in which no plain byte shows: scrambled from end to end, or plain only in hidden gaps.

    The file is read as if wholly scrambled. When that reading is a complete
    picture, each of its marker and length bytes and every stuffing clue
    inside its scans is a proven offset, and every profile with a period
    shorter than the file that agrees with them all is hashed. One matching
    is the answer. None matching leaves only profiles whose first plain byte
    lies past the end of the file, and those all restore it the same way.
    Returns ``(CryptorParams, proof)`` or None when this cannot be settled.
    """
    plain = bytes(data[:end]).translate(bytes(value ^ key for value in range(256)))
    try:
        chain, scans, stop = _jpeg_structure(plain, end)
    except ImageError:
        return None
    if stop != end:
        return None
    observations = [(offset, True) for offset in chain]
    for start, finish in scans:
        checkpoint()
        observations += _jpeg_clues(data, start, finish, key)
    log(f"Picture: no plain byte shows. Testing every profile with a boundary inside the file "
        f"against the hash ({len(observations):,} proven offsets).")
    params, complete = _exhaust(observations, end, key, target, checkpoint, report)
    if params is not None:
        return params, "parameter_hash"
    if complete and all(encrypted for _, encrypted in observations):
        log("Picture: no such profile matches, so the file is scrambled from end to end.")
        return reference.CryptorParams(end, end, key), "elimination"
    return None


def discover(data, end, target, detected, log, checkpoint, progress=None):
    """Return ``(CryptorParams, proof)`` for a wrapped picture.

    ``end`` is the payload size without the trailer, ``target`` the trailer
    hash and ``detected`` the result of :func:`detect`. ``checkpoint`` is
    called often and may raise to cancel; ``progress`` gets a fraction while
    a long search runs (it can use every CPU core). Raises :class:`ImageError`
    when no profile can be proven. ``proof`` is ``"parameter_hash"``, or for
    a file scrambled from end to end ``"structure"`` (PNG) or
    ``"elimination"`` (JPEG): the caller must then run :func:`inspect` with
    ``strict=True`` on the recovered file.
    """
    name, key = detected
    report = progress or (lambda fraction: None)
    if name == "png":
        proven, doubtful, whole = _png_scan(data, end, key, checkpoint)
        attempts = [proven + doubtful, proven] if doubtful else [proven]
    else:
        attempts, proven = _jpeg_evidence(data, end, key, checkpoint)
        whole = False
    changes = _changes(attempts[0])
    log(f"Picture ({name}): {len(set(attempts[0])):,} proven states, {len(changes):,} scramble boundaries located.")
    # A period shorter than the file: the states change back and forth.
    for observations in attempts:
        params = _solve(observations, key, target, checkpoint)
        if params is not None:
            return params, "parameter_hash"
    # No plain byte anywhere.
    if whole and not changes:
        return reference.CryptorParams(end, end, key), "structure"
    if whole and len(changes) == 1 and changes[0][1] == changes[0][0] + 1 and not changes[0][2]:
        return reference.CryptorParams(end, changes[0][1], key), "structure"
    if name == "jpeg" and all(encrypted for _, encrypted in proven):
        found = _jpeg_whole(data, end, key, target, log, checkpoint, report)
        if found is not None:
            return found
    # One change from scrambled to plain: the period is longer than the file.
    budget, searched, told = [_allowance(SINGLE_HASHES_PER_WORKER)], set(), False
    for observations in attempts:
        changes = _changes(observations)
        if len(changes) != 1 or changes[0][2]:
            continue
        if not told:
            log("Picture: one boundary only, so the period is longer than the file; trying longer periods.")
            told = True
        low_edge, high_edge = changes[0][:2]
        if name == "jpeg":
            found = _jpeg_boundaries(data, end, key, low_edge, high_edge, checkpoint)
            if found:
                log(f"Picture: decoding narrows the boundary to {len(found):,} offset(s) "
                    f"of {high_edge - low_edge:,}.")
                params = _solve_single(observations, key, target, checkpoint, budget, found, report, searched)
                if params is not None:
                    return params, "parameter_hash"
        params = _solve_single(observations, key, target, checkpoint, budget, None, report, searched)
        if params is not None:
            return params, "parameter_hash"
    # Last resort: every period shorter than the file that the proven states allow.
    if any(not encrypted for _, encrypted in proven):
        params, _ = _exhaust(proven, end, key, target, checkpoint, report)
        if params is not None:
            return params, "parameter_hash"
    raise ImageError("Đã thử hết các cách dò trong giới hạn cho phép nhưng chưa xác định được thông số mã hóa "
                     "của ảnh này. Điều này chưa có nghĩa là ảnh bị hỏng.")


def _inspect_png(data, size, strict):
    if bytes(data[:8]) != PNG_SIGNATURE:
        raise ImageError("Không phải ảnh PNG.")
    position, info, pixels = 8, None, 0
    while position + 12 <= size:
        length = int.from_bytes(data[position:position + 4], "big")
        stop = position + 12 + length
        if stop > size:
            raise ImageError("Ảnh PNG bị cắt cụt.")
        kind = bytes(data[position + 4:position + 8])
        if zlib.crc32(data[position + 4:stop - 4]) != int.from_bytes(data[stop - 4:stop], "big"):
            raise ImageError(f"Ảnh PNG sai mã kiểm tra (CRC) tại vị trí {position:,}.")
        if position == 8:
            if kind != b"IHDR" or length != 13:
                raise ImageError("Ảnh PNG thiếu phần đầu IHDR.")
            info = {"format": "png", "width": int.from_bytes(data[16:20], "big"),
                    "height": int.from_bytes(data[20:24], "big"), "bit_depth": data[24], "color_type": data[25]}
        pixels += kind == b"IDAT"
        position = stop
        if kind == b"IEND":
            break
    else:
        raise ImageError("Ảnh PNG thiếu phần kết thúc IEND.")
    if info is None or not pixels or not info["width"] or not info["height"]:
        raise ImageError("Ảnh PNG không có dữ liệu hình.")
    if strict and position != size:
        raise ImageError("Có dữ liệu lạ sau phần kết thúc của ảnh PNG.")
    return info


def _inspect_jpeg(data, size, strict):
    """Walk the header segments up to the first scan.

    ``strict`` also follows every scan to the closing EOI, rejects data after
    it and, for a baseline picture, decodes the entropy-coded data to the
    last block.
    """
    if bytes(data[:3]) != JPEG_SIGNATURE:
        raise ImageError("Không phải ảnh JPEG.")
    position, info = 2, None
    while True:
        if position + 4 > size or data[position] != 0xFF:
            raise ImageError("Cấu trúc ảnh JPEG không hợp lệ hoặc bị cắt cụt.")
        marker = data[position + 1]
        if marker == 0xFF:          # fill byte before a marker
            position += 1
            continue
        if marker < 0xC0 or marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            raise ImageError("Cấu trúc ảnh JPEG không hợp lệ.")
        length = int.from_bytes(data[position + 2:position + 4], "big")
        if length < 2 or position + 2 + length > size:
            raise ImageError("Ảnh JPEG bị cắt cụt.")
        if marker in _SOF_MARKERS and info is None and length >= 7:
            info = {"format": "jpeg", "height": int.from_bytes(data[position + 5:position + 7], "big"),
                    "width": int.from_bytes(data[position + 7:position + 9], "big"),
                    "baseline": marker == 0xC0 and data[position + 4] == 8}
        if marker == 0xDA:
            break
        position += 2 + length
    if info is None or not info["width"] or not info["height"]:
        raise ImageError("Ảnh JPEG không có dữ liệu hình.")
    baseline = info.pop("baseline")
    if strict:
        plain = bytes(data[:size])
        if _jpeg_structure(plain, size)[2] != size:
            raise ImageError("Có dữ liệu lạ sau phần kết thúc của ảnh JPEG.")
        layout = _jpeg_layout(plain) if baseline else None
        if layout is not None and _jpeg_walk(plain, layout, (layout[0], 0, 0, 0, 0), size)[0] != "end":
            raise ImageError("Dữ liệu hình của ảnh JPEG không giải mã được trọn vẹn.")
    return info


def inspect(data, size, name, strict=False):
    """Validate a plain picture and return its format and dimensions.

    PNG: every chunk CRC up to IEND; ``strict`` also rejects data after IEND.
    JPEG: the header segments up to the first scan (it has no checksum);
    ``strict`` adds every scan up to the EOI and a decode of baseline data.
    """
    try:
        info = (_inspect_png if name == "png" else _inspect_jpeg)(data, size, strict)
    except IndexError as error:
        raise ImageError("Ảnh bị cắt cụt.") from error
    info["validation"] = ("full_structure" if name == "png" else
                          "structure_and_entropy_data" if strict else "container_and_image_metadata")
    return info
