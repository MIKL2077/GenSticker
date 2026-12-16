from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageSequence

from meme_generator.features import animation, expression_runtime, frame_render, storage, worker


def animated_input(frames, durations, loop=0):
    output = BytesIO()
    frames[0].save(output, 'GIF', save_all=True, append_images=frames[1:], duration=durations,
                   loop=loop, disposal=2)
    return output


class PipelineTests(unittest.TestCase):
    def test_full_palette_is_limited_to_driven_animations_and_recovers_oversize(self):
        frames = [Image.new('RGB', (64, 64), color) for color in ('red', 'green', 'blue')]
        durations = [60, 90, 130]
        with patch.object(animation, 'shared_palette', wraps=animation.shared_palette) as shared:
            legacy = frame_render.encode_timeline(frames, durations, driven=False).getvalue()
            shared.assert_not_called()
            actual = frame_render.encode_timeline(frames, durations, driven=True)
            shared.assert_called_once()
        with Image.open(actual) as decoded:
            self.assertEqual(decoded.n_frames, len(frames))
            for index, frame in enumerate(ImageSequence.Iterator(decoded)):
                self.assertEqual(frame.info['duration'], durations[index])
                self.assertEqual(frame.convert('RGB').tobytes(), frames[index].tobytes())
        oversized = BytesIO(bytes(4 * 1024 * 1024 + 1))
        with patch.object(frame_render, '_encode_gif', side_effect=[oversized, BytesIO(legacy)]) as encode:
            self.assertEqual(frame_render.encode_timeline(frames, durations, driven=True).getvalue(), legacy)
            self.assertEqual(encode.call_count, 2)
        with patch.object(frame_render, '_encode_gif', return_value=oversized):
            with self.assertRaisesRegex(ValueError, 'too large'):
                frame_render.encode_timeline(frames, durations, driven=True)

    def test_sparse_color_loss_uses_the_legacy_full_encoder(self):
        frames = [Image.new('RGB', (192, 192), 'white') for _ in range(3)]
        for index, image in enumerate(frames):
            image.putpixel((index, 0), (0, 0, 0))
        self.assertIsNone(animation.shared_palette(frames, colors=256, edge=48))
        durations = [50, 100, 150]
        self.assertEqual(frame_render.encode_timeline(frames, durations, driven=True).getvalue(),
                         frame_render.encode_timeline(frames, durations, driven=False).getvalue())

    def test_concurrent_misses_share_detection_even_when_face_is_missing(self):
        for expected in (object(), None):
            cache = {}
            barrier = threading.Barrier(2)

            def prepare(source):
                time.sleep(.02)
                return expected

            def get():
                barrier.wait(timeout=5)
                return expression_runtime.prepared_portrait(None, 0, cache)

            with patch.object(expression_runtime, 'prepare', side_effect=prepare) as call:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    tasks = [pool.submit(get) for _ in range(2)]
                    self.assertTrue(all(task.result() is expected for task in tasks))
                self.assertEqual(call.call_count, 1)
                expression_runtime.prepared_portrait(None, 1, cache)
                expression_runtime.prepared_portrait(None, 0, {})
                self.assertEqual(call.call_count, 3)

    def test_slots_are_assigned_before_dispatch_and_failures_are_replaced(self):
        rows = [{'key': index, 'spec': '"duration_ms"' * length}
                for index, length in enumerate([20, 14, 3, 12, 11, 6, 4, 5, 30, 9])]
        done = set()
        groups = worker.render_batches(done, iter(rows))
        self.assertEqual(next(groups), [(2, rows[2])])
        done.add(2)
        for slot, row in next(groups):
            self.assertEqual(row['key'], slot)
            if slot != 4:
                done.add(slot)
        self.assertEqual(next(groups), [(4, rows[9])])
        done.add(4)
        self.assertEqual(list(groups), [])

    def test_recovery_keeps_finished_slots_and_handles_exhaustion(self):
        done = {0, 1, 4, 7}
        rows = [{'key': 2}, {'key': 3}]
        groups = worker.render_batches(done, iter(rows))
        self.assertEqual(next(groups), [(2, rows[0]), (3, rows[1])])
        self.assertEqual(list(groups), [])
        self.assertEqual(list(worker.render_batches(set(), iter(()))), [])

    def test_single_pixel_motion_survives_preview_and_original_is_unchanged(self):
        frames = []
        for offset in (3, 6, 10, 13):
            image = Image.new('RGB', (192, 192), 'white')
            image.putpixel((offset, 0), (255, 0, 0))
            frames.append(image)
        durations = [40, 60, 80, 120]
        original = animated_input(frames, durations, loop=3)
        raw = original.getvalue()
        extension, full, thumbnail = animation.encode_result(original)
        self.assertEqual(extension, 'gif')
        self.assertEqual(full, raw)
        with Image.open(BytesIO(thumbnail)) as decoded:
            self.assertEqual(decoded.info['loop'], 3)
            self.assertEqual(decoded.n_frames, 4)
            for index, frame in enumerate(ImageSequence.Iterator(decoded)):
                self.assertEqual(frame.info['duration'], durations[index])
                self.assertEqual(frame.convert('RGB').tobytes(), frames[index].tobytes())

    def test_preview_keeps_transparency_composite_loop_and_skipped_frame_times(self):
        frames = []
        for index in range(42):
            image = Image.new('RGBA', (45, 48))
            image.paste('blue', (index, 2, index + 3, 28))
            frames.append(image)
        original = animated_input(frames, [60] * 42, loop=2)
        _, full, thumbnail = animation.encode_result(original)
        self.assertEqual(full, original.getvalue())
        with Image.open(BytesIO(thumbnail)) as decoded:
            self.assertEqual(decoded.info['loop'], 2)
            self.assertEqual(decoded.n_frames, 21)
            for index, frame in enumerate(ImageSequence.Iterator(decoded)):
                self.assertEqual(frame.info['duration'], 120)
                self.assertEqual(frame.convert('RGB').getpixel((0, 35)), (255, 255, 255))
                self.assertEqual(frame.convert('RGB').getpixel((2 * index, 6)), (0, 0, 255))

    def test_quota_guard_covers_exact_encoded_bytes_and_both_writes(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            original = BytesIO()
            Image.new('RGB', (400, 200), 'orange').save(original, 'PNG')
            encoded = animation.encode_result(original)
            events = []

            @contextmanager
            def guard(owner, incoming):
                self.assertEqual(owner, 'alice')
                self.assertEqual(incoming, len(encoded[1]) + len(encoded[2]))
                self.assertEqual(events, ['encoded'])
                self.assertFalse(list(directory.iterdir()))
                yield
                self.assertEqual(len(list(directory.iterdir())), 2)
                events.append('written')

            def encode(output):
                events.append('encoded')
                return encoded

            with patch.object(storage, 'write_guard', guard), patch.object(animation, 'encode_result', encode):
                animation.save_result_files(original, directory, 0, 'alice')
            self.assertEqual(events, ['encoded', 'written'])
            with patch.object(storage, 'write_guard', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    animation.save_result_files(original, directory, 1, 'alice')
            self.assertEqual(len(list(directory.iterdir())), 2)

    def test_state_inventory_skips_links_and_enforces_file_cap(self):
        with TemporaryDirectory() as folder, patch.object(storage, 'root', return_value=Path(folder)):
            directory = Path(folder)
            sub = directory / 'deep'
            sub.mkdir()
            (directory / 'empty').touch()
            (sub / 'payload').write_bytes(b'12345')
            (sub / 'cycle').symlink_to(directory)
            (directory / 'alias').symlink_to(sub / 'payload')
            self.assertEqual(storage.state_usage(), (5, 2))
            (sub / 'more').write_bytes(b'123')
            with patch.object(storage, 'limit', return_value=1):
                self.assertEqual(storage.state_usage()[1], 2)
