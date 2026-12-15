"""Cut generated videos and compare every decoded frame with the source range."""
from array import array
from contextlib import redirect_stderr
import io
import json
from fractions import Fraction
import math
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import edgecut  # noqa: E402

H264 = ('-c:v', 'libx264', '-g', '25', '-bf', '2')


def make_video(path, *codec_args, seconds=8, audio_codec='aac', rate='25'):
    """Generate moving video and optional sine audio, with explicit codec settings."""
    audio = ['-f', 'lavfi', '-i', 'sine=f=440:r=48000'] if audio_codec else []
    audio_output = ['-c:a', audio_codec] if audio_codec else ['-an']
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', f'testsrc2=s=160x90:r={rate}',
                    *audio, '-t', str(seconds), *(codec_args or H264), *audio_output, str(path)],
                   check=True, capture_output=True, timeout=30)


def probe_packets(path, stream):
    return json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-select_streams', stream, '-show_packets', '-show_data_hash', 'sha256',
        '-show_entries', 'packet=pts_time,dts_time,data_hash', '-of', 'json', str(path)], timeout=30))['packets']


def frame_hashes(path, start=None, end=None):
    """MD5 of each decoded video frame, optionally only frames shown in [start, end)."""
    select = ['-vf', f'select=gte(t\\,{start})*lt(t\\,{end})'] if start is not None else []
    output = subprocess.check_output(['ffmpeg', '-v', 'error', '-copyts', '-i', str(path), '-map', '0:v', *select,
                                      '-fps_mode', 'passthrough', '-f', 'framemd5', '-'], text=True, timeout=30)
    return [line.rsplit(',', 1)[1].strip() for line in output.splitlines() if not line.startswith('#')]


def gray_frames(path, start=None, end=None):
    filters = ['-vf', f'select=gte(t\\,{start})*lt(t\\,{end})'] if start is not None else []
    return subprocess.check_output(['ffmpeg', '-v', 'error', '-copyts', '-i', str(path), '-map', '0:v:0',
        *filters, '-fps_mode', 'passthrough', '-pix_fmt', 'gray', '-f', 'rawvideo', '-'], timeout=30)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and FFprobe required')
class EdgecutTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def cut(self, source, start, end, **kwargs):
        events = []
        work = self.directory / f'work-{len(list(self.directory.glob("work-*")))}'
        work.mkdir()
        output = edgecut.cut(source, start, end, work, event=lambda status, **d: events.append((status, d)), **kwargs)
        return output, events

    def assert_reencoded_clip(self, output, source, start, end, *, audio=True, expected_size=None, min_psnr=28):
        """Frame-accurate H.264 yuv420p output matching a -copyts reference decode."""
        start, end = Fraction(str(start)), Fraction(str(end))
        expected, actual = frame_hashes(source, start, end), frame_hashes(output)
        self.assertEqual(len(actual), len(expected))
        output_packets = probe_packets(output, 'v:0')
        self.assertEqual(len(output_packets), len(expected))
        dts = [Fraction(p['dts_time']) for p in output_packets]
        self.assertTrue(all(a < b for a, b in zip(dts, dts[1:])), 'DTS must strictly increase')
        info = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_entries',
            'stream=codec_type,codec_name,codec_tag_string,pix_fmt,width,height,start_time:stream_side_data=rotation',
            '-of', 'json', str(output)], timeout=30))
        streams = info['streams']
        self.assertEqual({s['codec_type'] for s in streams}, {'video', 'audio'} if audio else {'video'})
        video = next(s for s in streams if s['codec_type'] == 'video')
        self.assertEqual(video['codec_name'], 'h264')
        self.assertEqual(video['codec_tag_string'], 'avc1')
        self.assertEqual(video['pix_fmt'], 'yuv420p')
        self.assertFalse(any(side.get('rotation') for side in video.get('side_data_list', [])))
        if expected_size is not None:
            self.assertEqual((video['width'], video['height']), expected_size)
        self.assertTrue(all(abs(float(s['start_time'])) < 0.03 for s in streams))
        original, written = gray_frames(source, start, end), gray_frames(output)
        self.assertEqual(len(original), len(written))
        frame_size = video['width'] * video['height']
        self.assertEqual(len(written) // frame_size, len(expected))
        for index in range(len(expected)):
            low, high = index * frame_size, (index + 1) * frame_size
            mse = sum((a - b) ** 2 for a, b in zip(original[low:high], written[low:high])) / frame_size
            psnr = 10 * math.log10(255 ** 2 / mse) if mse else math.inf
            self.assertGreater(psnr, min_psnr, f'Frame {index} diverged from source (PSNR {psnr:.2f} dB)')

    def assert_exact_clip(self, output, source, start, end, copied, audio=True):
        """Same frames as the source range; the copied ones bit-identical."""
        start, end = Fraction(str(start)), Fraction(str(end))
        expected, actual = frame_hashes(source, start, end), frame_hashes(output)
        self.assertEqual(len(actual), len(expected))
        source_pts = sorted(Fraction(p['pts_time']) for p in probe_packets(source, 'v:0')
                            if start <= Fraction(p['pts_time']) < end)
        output_packets = probe_packets(output, 'v:0')
        output_pts = sorted(Fraction(p['pts_time']) for p in output_packets)
        self.assertEqual(len(source_pts), len(output_pts))
        for original, written in zip(source_pts, output_pts):
            self.assertLessEqual(abs(original - source_pts[0] - written), Fraction(1, 1000))
        dts = [Fraction(p['dts_time']) for p in output_packets]
        self.assertTrue(all(a < b for a, b in zip(dts, dts[1:])), 'DTS must strictly increase at joins')
        planned = edgecut.plan(source, start, end)
        body = [(a, b) for pts, a, b in zip(source_pts, expected, actual) if planned['k1'] <= pts < planned['k2']]
        self.assertEqual(len(body), copied)
        self.assertTrue(all(a == b for a, b in body), 'Every copied body frame must match at its exact position')
        info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries',
                                                   'stream=codec_type,start_time', '-of', 'json', str(output)]))
        self.assertEqual({s['codec_type'] for s in info['streams']}, {'video', 'audio'} if audio else {'video'})
        self.assertTrue(all(abs(float(s['start_time'])) < 0.03 for s in info['streams']))

    def test_copies_between_keyframes(self):
        source = self.directory / 'source 日本語.mp4'
        make_video(source, *H264, '-color_range', 'tv', '-color_primaries', 'bt709',
                   '-color_trc', 'bt709', '-colorspace', 'bt709')
        output, events = self.cut(source, 0.37, 5.62)
        plan = dict(events)['plan']
        self.assertEqual((plan['k1'], plan['k2'], plan['body_frames']), (1.0, 5.0, 100))
        self.assert_exact_clip(output, source, 0.37, 5.62, copied=100)
        def video_properties(path):
            return json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                '-show_entries', 'stream=pix_fmt,profile,color_range,color_space,color_transfer,color_primaries',
                '-of', 'json', str(path)], timeout=30))['streams'][0]

        # Some FFprobe builds omit transfer and primaries even for the source.
        self.assertEqual(video_properties(output), video_properties(source))
        original, written = gray_frames(source, 0.37, 5.62), gray_frames(output)
        self.assertEqual(len(original), len(written))
        frame_size = 160 * 90
        frame_count = len(original) // frame_size
        head = plan['head_frames']
        for index in [*range(head), *range(frame_count - plan['tail_frames'], frame_count)]:
            with self.subTest(edge_frame=index):
                low, high = index * frame_size, (index + 1) * frame_size
                mse = sum((a - b) ** 2 for a, b in zip(original[low:high], written[low:high])) / frame_size
                psnr = 10 * math.log10(255 ** 2 / mse) if mse else math.inf
                self.assertGreater(psnr, 30, 'Each re-encoded edge frame must preserve source content')

    def test_matroska_hevc_10_bit_and_ranges_on_keyframes(self):
        cases = [('matroska.mkv', H264, 0.37, 5.62, 100),
                 ('hevc.mp4', ('-c:v', 'libx265', '-x265-params',
                               'keyint=25:min-keyint=25:no-open-gop=1:log-level=error'), 0.37, 5.62, 100),
                 ('hevc open gop.mp4', ('-c:v', 'libx265', '-x265-params',
                                        'keyint=25:min-keyint=25:open-gop=1:log-level=error'), 0.37, 5.62, 98),
                 ('10 bit.mp4', (*H264, '-pix_fmt', 'yuv420p10le'), 0.37, 5.62, 100),
                 ('on keyframes.mp4', H264, 1, 3, 50),
                 ('head only.mp4', H264, 0.37, 5, 100),
                 ('to eof.mp4', H264, 0, 8, 175),
                 ('from zero.mp4', H264, 0, 2.3, 50)]
        for name, codec_args, start, end, copied in cases:
            with self.subTest(name):
                source = self.directory / name
                make_video(source, *codec_args)
                self.assert_exact_clip(self.cut(source, start, end)[0], source, start, end, copied)

    def test_unsuitable_sources_are_rejected_before_running(self):
        cases = [('xvid.avi', ('-c:v', 'mpeg4'), 0.37, 5.62, 'unsupported video codec mpeg4'),
                 ('short.mp4', H264, 1.2, 1.8, 'fewer than two IDR'),
                 ('past end.mp4', H264, 1, 9, 'range is outside the source duration')]
        for name, codec_args, start, end, reason in cases:
            with self.subTest(name):
                source = self.directory / name
                make_video(source, *codec_args)
                run = Mock()
                with self.assertRaisesRegex(edgecut.Unsupported, reason):
                    edgecut.cut(source, start, end, self.directory, run)
                run.assert_not_called()

    def test_failed_step_or_check_raises(self):
        source = self.directory / 'source.mp4'
        make_video(source)
        with patch('edgecut.mux_command', return_value=['ffmpeg', '-v', 'error', '-i', '/nonexistent', '-f', 'null', '-']):
            with self.assertRaisesRegex(edgecut.CutFailed, 'mux step exited'):
                self.cut(source, 0.37, 5.62)
        with patch('edgecut.verify', side_effect=edgecut.CutFailed('decode errors near a join')):
            with self.assertRaisesRegex(edgecut.CutFailed, 'decode errors'):
                self.cut(source, 0.37, 5.62)

    def test_custom_runner_failure_stops_at_each_stage(self):
        source = self.directory / 'source.mp4'
        make_video(source)
        stages = ['body', 'head', 'tail', 'clip']
        for index, stage in enumerate(stages):
            with self.subTest(stage=stage):
                work = self.directory / f'fail-{stage}'
                work.mkdir()
                observed = []
                def runner(command, engine):
                    self.assertEqual(engine, 'edgecut')
                    observed.append(Path(command[-1]).stem)
                    return (42, 'injected failure') if observed[-1] == stage else edgecut.run_quietly(command)
                name = 'mux' if stage == 'clip' else stage
                with self.assertRaisesRegex(edgecut.CutFailed, f'{name} step exited with 42: injected failure'):
                    edgecut.cut(source, 0.37, 5.62, work, run=runner)
                self.assertEqual(observed, stages[:index + 1])
                self.assertFalse((work / 'clip.mp4').exists())

    def test_command_line(self):
        source, output = self.directory / 'source.mp4', self.directory / 'clip.mp4'
        make_video(source)
        log = io.StringIO()
        with redirect_stderr(log):
            self.assertEqual(edgecut.main(['-v', str(source), '0:00.37', '5.62', str(output)]), 0)
        self.assertIn('plan ', log.getvalue())
        self.assertIn('+ ffmpeg ', log.getvalue())
        self.assert_exact_clip(output, source, 0.37, 5.62, copied=100)
        with patch('sys.stderr'):
            self.assertEqual(edgecut.main([str(source), '1.2', '1.8', str(self.directory / 'short.mp4')]), 2)
        self.assertFalse((self.directory / 'short.mp4').exists())

    def test_cut_many_parallel_ranges(self):
        source = self.directory / 'source.mp4'
        make_video(source)
        work = self.directory / 'batch'
        ranges = [(0.37, 2.37), (3.37, 5.37)]
        outputs = edgecut.cut_many(source, ranges, work, jobs=2)
        self.assertEqual([p.parent.name for p in outputs], ['cut-000', 'cut-001'])
        for (start, end), output in zip(ranges, outputs):
            planned = edgecut.plan(source, start, end)
            self.assert_exact_clip(output, source, start, end, copied=planned['body_frames'])

    def test_video_without_audio(self):
        source = self.directory / 'silent.mp4'
        make_video(source, audio_codec=None)
        self.assert_exact_clip(self.cut(source, 0.37, 5.62)[0], source, 0.37, 5.62, copied=100, audio=False)

    def test_decimal_frame_boundaries_include_start_and_exclude_end(self):
        source = self.directory / 'boundaries.mp4'
        make_video(source)
        for start, end in [(0.4, 5.4), (Fraction(2, 5), Fraction(27, 5))]:
            with self.subTest(start=start, end=end):
                p = edgecut.plan(source, start, end)
                self.assertEqual(p['first_frame'], Fraction(2, 5))
                self.assertEqual((p['head_frames'], p['body_frames'], p['tail_frames']), (15, 100, 10))
                output = self.cut(source, start, end)[0]
                self.assert_exact_clip(output, source, 0.4, 5.4, copied=100)

    def test_nonzero_ts_timestamps_and_range_near_eof(self):
        original, source = self.directory / 'source.mp4', self.directory / 'source.ts'
        make_video(original)
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(original), '-c', 'copy', str(source)],
                       check=True, capture_output=True, timeout=30)
        first = min(Fraction(p['pts_time']) for p in probe_packets(source, 'v:0'))
        # TS wraps AAC in ADTS headers; compare the original MP4 payloads,
        # shifted onto the TS timeline, rather than hashing transport headers.
        source_audio = probe_packets(original, 'a:0')
        self.assertGreater(first, 1)
        for low, high, copied in [(Fraction('0.37'), Fraction('5.62'), 100), (4, 8, 75)]:
            with self.subTest(low=low, high=high):
                start, end = first + low, first + high
                output = self.cut(source, start, end)[0]
                self.assert_exact_clip(output, source, start, end, copied=copied)
                expected_audio = [p for p in source_audio if start <= Fraction(p['pts_time']) + first < end]
                actual_audio = probe_packets(output, 'a:0')
                self.assertEqual([p['data_hash'] for p in actual_audio], [p['data_hash'] for p in expected_audio])

    def test_shifted_mp4_uses_video_end_timestamp_for_range_validation(self):
        original, source = self.directory / 'source.mp4', self.directory / 'shifted.mp4'
        make_video(original)
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(original), '-c', 'copy',
                        '-output_ts_offset', '5', str(source)], check=True, capture_output=True, timeout=30)
        self.assert_exact_clip(self.cut(source, Fraction('5.4'), Fraction('10.4'))[0],
                               source, Fraction('5.4'), Fraction('10.4'), copied=100)
        runner = Mock()
        with self.assertRaisesRegex(edgecut.Unsupported, 'range is outside'):
            edgecut.cut(source, 9, 14, self.directory, run=runner)
        runner.assert_not_called()

    def test_audio_boundaries_within_one_millisecond_of_packet_pts(self):
        source = self.directory / 'audio-boundaries.mp4'
        make_video(source)
        original = probe_packets(source, 'a:0')
        for start, end in [(Fraction('0.3841'), Fraction('5.6321')), (Fraction('0.384'), Fraction('5.632'))]:
            with self.subTest(start=start, end=end):
                output = self.cut(source, start, end)[0]
                expected = [p for p in original if start <= Fraction(p['pts_time']) < end]
                actual = probe_packets(output, 'a:0')
                self.assertEqual([p['data_hash'] for p in actual], [p['data_hash'] for p in expected])

    def test_audio_packets_are_copied_without_reencoding(self):
        for codec, suffix in [('aac', 'mp4'), ('libmp3lame', 'mkv')]:
            with self.subTest(codec=codec):
                source = self.directory / f'{codec}.{suffix}'
                make_video(source, audio_codec=codec)
                output = self.cut(source, 0.37, 5.62)[0]
                original = [p for p in probe_packets(source, 'a:0') if 0.37 <= float(p['pts_time']) < 5.62]
                written = probe_packets(output, 'a:0')
                self.assertGreater(len(written), 100)
                self.assertEqual([p['data_hash'] for p in written], [p['data_hash'] for p in original])
                first_frame = Fraction(10, 25)
                for before, after in zip(original, written):
                    self.assertLessEqual(abs(Fraction(before['pts_time']) - first_frame - Fraction(after['pts_time'])),
                                         Fraction(1, 1000))

    def test_pcm_audio_is_transcoded_to_aac(self):
        source = self.directory / 'pcm.mkv'
        make_video(source, audio_codec='pcm_s16le')
        output = self.cut(source, 0.37, 5.62)[0]
        self.assert_exact_clip(output, source, 0.37, 5.62, copied=100)
        streams = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(output)], timeout=30))['streams']
        audio = next(s for s in streams if s['codec_type'] == 'audio')
        self.assertEqual(audio['codec_name'], 'aac')
        self.assertEqual(audio['sample_rate'], '48000')
        decoded = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(output), '-map', '0:a:0',
                                           '-f', 's16le', '-'], timeout=30)
        self.assertGreater(len(decoded), 48000 * 2 * 5)
        samples = array('h', decoded)
        if sys.byteorder != 'little':
            samples.byteswap()
        rms = (sum(sample * sample for sample in samples) / len(samples)) ** 0.5
        self.assertGreater(rms, 2000, 'Transcoded audio must retain the sine signal')
        frequency = sum(a <= 0 < b for a, b in zip(samples, samples[1:])) * 48000 / len(samples)
        self.assertAlmostEqual(frequency, 440, delta=10)

    def test_fractional_frame_rate_and_tail_only_range(self):
        source = self.directory / 'ntsc.mp4'
        make_video(source, '-c:v', 'libx264', '-g', '30', '-bf', '2', rate='30000/1001')
        output = self.cut(source, 0, 5.62)[0]
        self.assert_exact_clip(output, source, 0, 5.62, copied=150)

    def test_output_uses_faststart_and_avc1_tag(self):
        source = self.directory / 'source.mp4'
        make_video(source)
        output = self.cut(source, 0.37, 5.62)[0]
        data = output.read_bytes()
        boxes, at = [], 0
        while at < len(data):
            size = int.from_bytes(data[at:at + 4], 'big')
            boxes.append(data[at + 4:at + 8])
            if size == 1:
                size = int.from_bytes(data[at + 8:at + 16], 'big')
            self.assertGreaterEqual(size, 8)
            at += size
        self.assertEqual(at, len(data))
        self.assertLess(boxes.index(b'moov'), boxes.index(b'mdat'))
        info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
            '-show_entries', 'stream=codec_tag_string', '-of', 'json', str(output)], timeout=30))
        self.assertEqual(info['streams'][0]['codec_tag_string'], 'avc1')

    def test_explicit_ffmpeg_and_ffprobe_paths_in_cut_and_cut_many(self):
        ffmpeg_bin = Path(shutil.which('ffmpeg'))
        ffprobe_bin = Path(shutil.which('ffprobe'))
        source = self.directory / 'explicit-paths.mp4'
        make_video(source)

        single_commands = []
        def record_single(command, engine):
            single_commands.append(command[0])
            return edgecut.run_quietly(command, engine)

        single_work = self.directory / 'explicit-single'
        single_work.mkdir()
        clip = edgecut.cut(source, 0.37, 5.62, single_work, run=record_single,
                           ffmpeg_path=ffmpeg_bin, ffprobe_path=ffprobe_bin)
        self.assert_exact_clip(clip, source, 0.37, 5.62, copied=100)
        self.assertTrue(single_commands)
        self.assertTrue(all(cmd == str(ffmpeg_bin) for cmd in single_commands))

        batch_commands = []
        def record_batch(command, engine):
            batch_commands.append(command[0])
            return edgecut.run_quietly(command, engine)
        record_batch.parallel_safe = True

        batch_work = self.directory / 'explicit-batch'
        clips = edgecut.cut_many(source, [(0.37, 5.62), (1.2, 6.4)], batch_work, run=record_batch, jobs=2,
                                 ffmpeg_path=ffmpeg_bin, ffprobe_path=ffprobe_bin)
        self.assertEqual(len(clips), 2)
        self.assert_exact_clip(clips[0], source, 0.37, 5.62, copied=100)
        self.assert_exact_clip(clips[1], source, 1.2, 6.4, copied=100)
        self.assertTrue(batch_commands)
        self.assertTrue(all(cmd == str(ffmpeg_bin) for cmd in batch_commands))

        cli_output = self.directory / 'explicit-cli.mp4'
        log = io.StringIO()
        with redirect_stderr(log):
            self.assertEqual(edgecut.main(['-v', '--ffmpeg', str(ffmpeg_bin), '--ffprobe', str(ffprobe_bin),
                                           str(source), '0.37', '5.62', str(cli_output)]), 0)
        self.assertIn(f'+ {shlex.quote(str(ffmpeg_bin))} ', log.getvalue())
        self.assert_exact_clip(cli_output, source, 0.37, 5.62, copied=100)

    def test_attached_pic_before_video_stream(self):
        clean_source = self.directory / 'clean-source.mp4'
        make_video(clean_source)
        raw_cover = self.directory / 'raw-cover.mp4'
        subprocess.run([
            'ffmpeg', '-v', 'error', '-nostdin',
            '-i', str(clean_source),
            '-f', 'lavfi', '-i', 'color=c=red:s=64x64:d=0.04',
            '-map', '0:v:0', '-map', '0:a:0', '-map', '1:v:0',
            '-c:v:0', 'copy', '-c:a', 'copy', '-c:v:1', 'mjpeg',
            '-disposition:v:1', 'attached_pic',
            str(raw_cover),
        ], check=True, capture_output=True, timeout=30)

        def split_boxes(buf):
            boxes, at = [], 0
            while at < len(buf):
                size = int.from_bytes(buf[at:at + 4], 'big')
                if size == 1:
                    size = int.from_bytes(buf[at + 8:at + 16], 'big')
                self.assertGreaterEqual(size, 8)
                boxes.append((buf[at + 4:at + 8], buf[at:at + size]))
                at += size
            self.assertEqual(at, len(buf))
            return boxes

        # FFmpeg's MP4 muxer always writes trak boxes before udta regardless of
        # -map order. Moving udta before trak inside moov reproduces real-world
        # MP4s where cover art is registered as stream 0 ahead of the video.
        reordered = bytearray()
        for box_type, box in split_boxes(raw_cover.read_bytes()):
            if box_type == b'moov':
                children = split_boxes(box[8:])
                mvhd = [b for t, b in children if t == b'mvhd']
                udta = [b for t, b in children if t == b'udta']
                rest = [b for t, b in children if t not in (b'mvhd', b'udta')]
                self.assertTrue(udta)
                body = b''.join(mvhd + udta + rest)
                reordered += len(box).to_bytes(4, 'big') + b'moov' + body
            else:
                reordered += box

        source = self.directory / 'with-cover-art.mp4'
        source.write_bytes(bytes(reordered))
        info = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error',
            '-show_entries', 'stream=index,codec_name:stream_disposition=attached_pic',
            '-of', 'json', str(source),
        ], timeout=30))
        self.assertEqual(info['streams'][0]['codec_name'], 'mjpeg')
        self.assertEqual(info['streams'][0]['disposition']['attached_pic'], 1)
        self.assertEqual(info['streams'][1]['codec_name'], 'h264')
        self.assertEqual(info['streams'][1]['disposition']['attached_pic'], 0)

        output, _ = self.cut(source, 0.37, 5.62)
        self.assert_exact_clip(output, clean_source, 0.37, 5.62, copied=100)

    def test_auto_mode_reencodes_unsupported_codecs_and_short_clips(self):
        # MPEG-4 / Xvid AVI with B-frames + MP3 audio
        avi = self.directory / 'xvid.avi'
        make_video(avi, '-c:v', 'mpeg4', '-bf', '2', '-g', '25', audio_codec='libmp3lame')
        with self.assertRaisesRegex(edgecut.Unsupported, 'unsupported video codec mpeg4'):
            self.cut(avi, 2.37, 5.62)
        output, events = self.cut(avi, 2.37, 5.62, mode='auto', strict=True)
        plan = dict(events)['plan']
        self.assertEqual(plan['mode'], 'reencode')
        self.assertIn('unsupported video codec mpeg4', plan['reason'])
        self.assert_reencoded_clip(output, avi, 2.37, 5.62)

        # Short clip within a single GOP (no safe keyframes inside [1.2, 1.8))
        short_src = self.directory / 'short-gop.mp4'
        make_video(short_src)
        with self.assertRaisesRegex(edgecut.Unsupported, 'fewer than two IDR'):
            self.cut(short_src, 1.2, 1.8)
        output, events = self.cut(short_src, 1.2, 1.8, mode='auto', strict=True)
        plan = dict(events)['plan']
        self.assertEqual(plan['mode'], 'reencode')
        self.assertIn('fewer than two IDR', plan['reason'])
        self.assert_reencoded_clip(output, short_src, 1.2, 1.8)

        # Smart-eligible range on the same source still uses the smart path under mode='auto'
        smart_out, smart_events = self.cut(short_src, 0.37, 5.62, mode='auto')
        self.assertEqual(dict(smart_events)['plan']['mode'], 'smart')
        self.assert_exact_clip(smart_out, short_src, 0.37, 5.62, copied=100)

    def test_short_cut_far_from_previous_keyframe(self):
        source = self.directory / 'long-gop.mp4'
        make_video(source, '-c:v', 'libx264', '-g', '250', '-sc_threshold', '0', '-bf', '2')
        # Seeking lands at 0, more than three seconds before the selected range.
        for mode in ('auto', 'reencode'):
            with self.subTest(mode=mode):
                output, _ = self.cut(source, 4.1, 4.7, mode=mode, strict=True)
                self.assert_reencoded_clip(output, source, 4.1, 4.7)

    def test_rotated_source_preserves_metadata_in_smart_mode_and_bakes_in_reencode(self):
        plain = self.directory / 'plain.mp4'
        make_video(plain)
        for mode in ('auto', 'reencode'):
            for start, end, reason in [(1, 9, 'range is outside'), (Fraction('0.001'), Fraction('0.01'), 'no frames')]:
                with self.subTest(mode=mode, start=start, end=end):
                    runner = Mock()
                    with self.assertRaisesRegex(edgecut.Unsupported, reason):
                        edgecut.cut(plain, start, end, self.directory, run=runner, mode=mode)
                    runner.assert_not_called()

        for deg, expected_rotation in [(90, 90), (-90, -90), (180, -180)]:
            with self.subTest(rotation=deg):
                rotated = self.directory / f'rotated-{deg}.mp4'
                subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-display_rotation:v:0', str(deg),
                                '-i', str(plain), '-c', 'copy', str(rotated)], check=True, capture_output=True, timeout=30)
                smart_out, smart_events = self.cut(rotated, 0.37, 5.62, strict=True)
                self.assertEqual(dict(smart_events)['plan']['mode'], 'smart')
                self.assert_exact_clip(smart_out, rotated, 0.37, 5.62, copied=100)
                info = json.loads(subprocess.check_output([
                    'ffprobe', '-v', 'error', '-select_streams', 'v:0',
                    '-show_entries', 'stream=width,height:stream_side_data=rotation', '-of', 'json', str(smart_out)],
                    timeout=30))['streams'][0]
                self.assertEqual((info['width'], info['height']), (160, 90))
                self.assertEqual(
                    next(side['rotation'] for side in info.get('side_data_list', []) if 'rotation' in side),
                    expected_rotation,
                )

        # Forced re-encode bakes rotation via FFmpeg autorotation
        rotated_90 = self.directory / 'rotated-90.mp4'
        reencode_out, _ = self.cut(rotated_90, 0.37, 2.62, mode='reencode', strict=True)
        self.assert_reencoded_clip(reencode_out, rotated_90, 0.37, 2.62, expected_size=(90, 160))

    def test_forced_reencode_normalizes_10bit_and_supports_rate_controls(self):
        source = self.directory / 'tenbit.mp4'
        make_video(source, *H264, '-pix_fmt', 'yuv420p10le')
        output, events = self.cut(source, 0.37, 2.62, mode='reencode', crf=20, preset='ultrafast', strict=True)
        self.assertEqual(dict(events)['plan']['mode'], 'reencode')
        self.assertNotIn('reason', dict(events)['plan'])
        self.assert_reencoded_clip(output, source, 0.37, 2.62)

        br_output, _ = self.cut(source, 0.37, 2.62, mode='reencode', bitrate='500k', preset='ultrafast', strict=True)
        self.assert_reencoded_clip(br_output, source, 0.37, 2.62, min_psnr=25)

    def test_cut_many_and_cli_with_auto_and_reencode_modes(self):
        source = self.directory / 'mixed.mp4'
        make_video(source)
        work = self.directory / 'batch-auto'
        events = []
        outputs = edgecut.cut_many(source, [(0.37, 5.62), (1.2, 1.8)], work,
                                   event=lambda status, **d: events.append((status, d)), jobs=2, mode='auto')
        self.assertEqual(len(outputs), 2)
        self.assert_exact_clip(outputs[0], source, 0.37, 5.62, copied=100)
        self.assert_reencoded_clip(outputs[1], source, 1.2, 1.8)
        plan_modes = {d['cut']: d['mode'] for status, d in events if status == 'plan'}
        self.assertEqual(plan_modes, {0: 'smart', 1: 'reencode'})

        cli_auto = self.directory / 'cli-auto.mp4'
        self.assertEqual(edgecut.main(['--mode', 'auto', str(source), '1.2', '1.8', str(cli_auto)]), 0)
        self.assert_reencoded_clip(cli_auto, source, 1.2, 1.8)

        cli_reencode = self.directory / 'cli-reencode.mp4'
        self.assertEqual(edgecut.main(['--mode', 'reencode', '--bitrate', '500k', '--preset', 'ultrafast',
                                       str(source), '0.37', '2.62', str(cli_reencode)]), 0)
        self.assert_reencoded_clip(cli_reencode, source, 0.37, 2.62, min_psnr=25)

        with redirect_stderr(io.StringIO()):
            self.assertEqual(edgecut.main(['--mode', 'auto', str(source), '1', '9',
                                           str(self.directory / 'invalid.mp4')]), 2)
        self.assertFalse((self.directory / 'invalid.mp4').exists())


if __name__ == '__main__':
    unittest.main()
