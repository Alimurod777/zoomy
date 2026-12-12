"""A recording must survive encoder hiccups, crashes and stale leftovers."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bot'))
import recorder as rec


def _dead_pid():
    proc = subprocess.Popen([sys.executable, '-c', 'pass'])
    proc.wait()
    return proc.pid


def _capture(path, seconds=2):
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=64x64:rate=10', '-f', 'lavfi', '-i', 'sine=frequency=440',
                    '-t', str(seconds), '-c:v', 'libx264', '-threads', '1', '-g', '10', '-c:a', 'aac',
                    '-movflags', '+frag_keyframe+empty_moov+default_base_moof', str(path)], check=True)


def _duration(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                          '-of', 'csv=p=0', str(path)], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


class StaleDisplayLockTests(unittest.TestCase):
    def test_lock_of_a_dead_process_is_stale(self):
        with tempfile.TemporaryDirectory() as folder:
            lock = Path(folder) / '.X99-lock'
            lock.write_text(f'{_dead_pid():>10}\n')
            self.assertTrue(rec._x_lock_is_stale(str(lock)))

    def test_lock_of_a_running_process_is_never_stale(self):
        with tempfile.TemporaryDirectory() as folder:
            lock = Path(folder) / '.X99-lock'
            lock.write_text(f'{os.getpid():>10}\n')
            self.assertFalse(rec._x_lock_is_stale(str(lock)))

    def test_unreadable_lock_is_treated_as_live(self):
        with tempfile.TemporaryDirectory() as folder:
            lock = Path(folder) / '.X99-lock'
            lock.write_text('not a pid')
            self.assertFalse(rec._x_lock_is_stale(str(lock)))
            self.assertFalse(rec._x_lock_is_stale(str(Path(folder) / 'missing')))


class StaleDisplaySlotTests(unittest.IsolatedAsyncioTestCase):
    async def test_slot_with_a_stale_lock_is_reused(self):
        pool = rec.DisplayPool(base=99, max_slots=1)
        pool._ensure_pulseaudio = AsyncMock()
        proc = Mock(poll=Mock(return_value=None))
        with patch.object(rec.os.path, 'exists', return_value=True), \
             patch.object(rec, '_x_lock_is_stale', side_effect=lambda path: path == '/tmp/.X99-lock'), \
             patch.object(rec.subprocess, 'Popen', return_value=proc) as launch, \
             patch.object(rec.subprocess, 'run'), patch.object(rec.asyncio, 'sleep', AsyncMock()):
            number, display, _ = await pool.acquire()
        self.assertEqual((number, display), (99, ':99'))
        self.assertIn(':99', launch.call_args.args[0])


class EncoderCommandTests(unittest.TestCase):
    def test_both_inputs_get_a_deep_queue_and_audio_is_kept_in_sync(self):
        recorder = rec.ZoomRecorder(display=':99', sink='virtual_99.monitor')
        with tempfile.TemporaryDirectory() as folder, patch.object(rec.subprocess, 'Popen') as launch:
            recorder._start_ffmpeg(str(Path(folder) / 'video.mp4'))
            recorder._ffmpeg_log.close()
        cmd = launch.call_args.args[0]
        inputs = [i for i, arg in enumerate(cmd) if arg == '-i']
        self.assertEqual(len(inputs), 2)
        queues = [i for i, arg in enumerate(cmd) if arg == '-thread_queue_size']
        self.assertEqual(len(queues), 2)
        self.assertLess(queues[0], inputs[0])
        self.assertTrue(inputs[0] < queues[1] < inputs[1])
        self.assertIn('aresample=async=1', cmd[cmd.index('-af') + 1])

    def test_log_of_an_earlier_part_survives_the_next_encoder_start(self):
        recorder = rec.ZoomRecorder()
        with tempfile.TemporaryDirectory() as folder, patch.object(rec.subprocess, 'Popen'):
            recorder._start_ffmpeg(str(Path(folder) / 'video.mp4'))
            recorder._ffmpeg_log.write('first part failure\n')
            recorder._ffmpeg_log.close()
            recorder._start_ffmpeg(str(Path(folder) / 'video.part2.mp4'))
            recorder._ffmpeg_log.close()
            log = (Path(folder) / '.ffmpeg.log').read_text()
        self.assertIn('first part failure', log)
        self.assertIn('video.part2.mp4', log)


class EncoderRestartTests(unittest.IsolatedAsyncioTestCase):
    def _recorder(self, folder, **callbacks):
        recorder = rec.ZoomRecorder(recording_prefix='talk', **callbacks)
        recorder.output_path = Path(folder) / 'talk.mp4'
        recorder._segments = [recorder.output_path]
        recorder._record_start_time = 0.0
        return recorder

    def test_restart_continues_in_a_new_part_until_the_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            recorder = self._recorder(folder)
            recorder._start_ffmpeg = Mock(return_value=Mock())
            for expected in range(2, 2 + rec._ENCODER_RESTART_LIMIT):
                recorder._ffmpeg = Mock(returncode=1)
                self.assertTrue(recorder._restart_encoder())
                self.assertEqual(recorder._segments[-1].name, f'talk.part{expected}.mp4')
            recorder._ffmpeg = Mock(returncode=1)
            self.assertIsNone(recorder._capture_stopped_at)
            self.assertFalse(recorder._restart_encoder())
            self.assertIsNone(recorder._ffmpeg)
            self.assertEqual(len(recorder._segments), 1 + rec._ENCODER_RESTART_LIMIT)
            # The duration clock stops with the encoder.
            self.assertIsNotNone(recorder._capture_stopped_at)

    def test_restart_budget_refills_after_a_stable_stretch(self):
        with tempfile.TemporaryDirectory() as folder:
            recorder = self._recorder(folder)
            recorder._start_ffmpeg = Mock(return_value=Mock())
            clock = [1000.0]
            with patch.object(rec.time, 'monotonic', side_effect=lambda: clock[0]):
                for _ in range(rec._ENCODER_RESTART_LIMIT):
                    recorder._ffmpeg = Mock(returncode=1)
                    self.assertTrue(recorder._restart_encoder())
                clock[0] += rec._ENCODER_RESTART_WINDOW_SECS + 1
                recorder._ffmpeg = Mock(returncode=1)
                self.assertTrue(recorder._restart_encoder())

    def test_failed_relaunch_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as folder:
            recorder = self._recorder(folder)
            recorder._start_ffmpeg = Mock(side_effect=OSError('ffmpeg missing'))
            recorder._ffmpeg = Mock(returncode=1)
            self.assertFalse(recorder._restart_encoder())
            self.assertEqual(recorder._segments, [recorder.output_path])

    async def test_watch_loop_keeps_recording_after_an_encoder_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            on_error, on_waiting = AsyncMock(), AsyncMock()
            recorder = self._recorder(folder, on_error=on_error, on_waiting=on_waiting)
            recorder._ffmpeg = Mock(poll=Mock(return_value=1), returncode=1)
            healthy = Mock(poll=Mock(return_value=None))
            recorder._start_ffmpeg = Mock(return_value=healthy)
            recorder._handle_breakout_invite = AsyncMock()
            recorder._dismiss_blocking_dialogs = AsyncMock()

            async def state(_page):
                recorder._stop_event.set()
                return 'admitted'
            recorder._state = state
            page = Mock(url='https://zoom.us/wc/1/join')
            outcome = await recorder._watch_meeting(page)
        self.assertEqual(outcome, 'stopped')
        self.assertIs(recorder._ffmpeg, healthy)
        self.assertFalse(recorder._session_errored)
        self.assertEqual([p.name for p in recorder._segments], ['talk.mp4', 'talk.part2.mp4'])
        on_error.assert_not_awaited()
        on_waiting.assert_awaited_once()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg required')
    async def test_unrecoverable_encoder_still_delivers_what_was_recorded(self):
        with tempfile.TemporaryDirectory() as folder:
            on_error = AsyncMock()
            recorder = self._recorder(folder, on_error=on_error)
            _capture(recorder.output_path)
            recorder._encoder_restarts = rec._ENCODER_RESTART_LIMIT
            recorder._encoder_restarted_at = rec.time.monotonic()
            recorder._ffmpeg = Mock(poll=Mock(return_value=1), returncode=1)
            outcome = await recorder._watch_meeting(Mock(url='https://zoom.us/wc/1/join'))
        self.assertEqual(outcome, 'encoder_failed')
        self.assertFalse(recorder._session_errored)
        self.assertTrue(recorder._stop_event.is_set())
        self.assertIn('saqlandi', on_error.await_args.args[0])

    async def test_encoder_that_never_produced_video_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            on_error = AsyncMock()
            recorder = self._recorder(folder, on_error=on_error)
            recorder._encoder_restarts = rec._ENCODER_RESTART_LIMIT
            recorder._encoder_restarted_at = rec.time.monotonic()
            recorder._ffmpeg = Mock(poll=Mock(return_value=1), returncode=1)
            outcome = await recorder._watch_meeting(Mock(url='https://zoom.us/wc/1/join'))
        self.assertEqual(outcome, 'encoder_failed')
        self.assertTrue(recorder._session_errored)
        on_error.assert_awaited_once()


class PlayableProbeTests(unittest.TestCase):
    def test_probe_that_cannot_run_or_is_killed_never_condemns_a_part(self):
        with patch.object(rec.subprocess, 'run', side_effect=FileNotFoundError('ffprobe')):
            self.assertTrue(rec.ZoomRecorder._segment_is_playable(Path('talk.mp4')))
        with patch.object(rec.subprocess, 'run', return_value=Mock(returncode=-9, stdout=b'')):
            self.assertTrue(rec.ZoomRecorder._segment_is_playable(Path('talk.mp4')))

    def test_part_without_a_video_packet_is_not_playable(self):
        with patch.object(rec.subprocess, 'run', return_value=Mock(returncode=0, stdout=b'\n')):
            self.assertFalse(rec.ZoomRecorder._segment_is_playable(Path('talk.mp4')))
        with patch.object(rec.subprocess, 'run', return_value=Mock(returncode=1, stdout=b'')):
            self.assertFalse(rec.ZoomRecorder._segment_is_playable(Path('talk.mp4')))
        with patch.object(rec.subprocess, 'run', return_value=Mock(returncode=0, stdout=b'4096\n')):
            self.assertTrue(rec.ZoomRecorder._segment_is_playable(Path('talk.mp4')))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg required')
class FinalizePartsTests(unittest.TestCase):
    def test_part_above_the_header_size_is_never_dropped(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / 'talk.mp4', Path(folder) / 'talk.part2.mp4'
            _capture(first)
            _capture(second)
            recorder = rec.ZoomRecorder(recording_prefix='talk')
            recorder.output_path = first
            recorder._segments = [first, second]
            # Even a probe that calls every part empty must not cost footage.
            with patch.object(rec, '_EMPTY_PART_MAX_BYTES', 1), \
                 patch.object(rec.ZoomRecorder, '_segment_is_playable', return_value=False) as probe:
                recorder._finalize_segments()
            probe.assert_not_called()
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['talk.mp4'])
            self.assertGreater(_duration(first), 3.5)

    def test_header_only_part_does_not_strand_the_parts_after_it(self):
        with tempfile.TemporaryDirectory() as folder:
            first, broken, last = (Path(folder) / name for name in
                                   ('talk.mp4', 'talk.part2.mp4', 'talk.part3.mp4'))
            _capture(first)
            _capture(last)
            # What an encoder killed right after start leaves: a header, no frames.
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=64x64:rate=10', '-frames:v', '0', '-c:v', 'libx264',
                            '-movflags', '+frag_keyframe+empty_moov+default_base_moof', str(broken)])
            if not broken.exists() or not broken.stat().st_size:
                broken.write_bytes(b'\x00\x00\x00\x08free')
            recorder = rec.ZoomRecorder(recording_prefix='talk')
            recorder.output_path = first
            recorder._segments = [first, broken, last]
            recorder._finalize_segments()
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['talk.mp4'])
            self.assertGreater(_duration(first), 3.5)

    def test_recording_whose_first_part_is_missing_still_lands_in_the_output_file(self):
        with tempfile.TemporaryDirectory() as folder:
            output, part = Path(folder) / 'talk.mp4', Path(folder) / 'talk.part2.mp4'
            _capture(part)
            recorder = rec.ZoomRecorder(recording_prefix='talk')
            recorder.output_path = output
            recorder._segments = [output, part]
            recorder._finalize_segments()
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ['talk.mp4'])
            self.assertGreater(_duration(output), 1.5)


if __name__ == '__main__':
    unittest.main()
