"""Input validation and failure contracts that do not require FFmpeg."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import edgecut


class TimeTests(unittest.TestCase):
    def test_valid_times(self):
        for text, expected in [('0', 0), ('83.5', 83.5), ('1:23.5', 83.5), ('1:01:23', 3683),
                               ('123:59.5', 7439.5), ('100:00:00', 360000), ('00:00:00.001', 0.001)]:
            with self.subTest(text=text):
                self.assertEqual(edgecut.parse_time(text), Fraction(str(expected)))

    def test_decimal_times_remain_exact_through_cli_parsing(self):
        self.assertEqual(edgecut.parse_time('0.4'), Fraction(2, 5))
        self.assertEqual(edgecut.parse_time('0:00.4'), Fraction(2, 5))
        self.assertEqual(edgecut.parse_time('5.4'), Fraction(27, 5))

    def test_invalid_times_raise_argument_error(self):
        for text in ['', '-1', '+1', '1:60', '1:61:00', 'abc', '1:2:3:4', 'nan', 'inf', '1e3',
                     ' 1', '1 ', ':1', '1:', '.5', '1.', '1:2.5:3']:
            with self.subTest(text=text), self.assertRaises(argparse.ArgumentTypeError):
                edgecut.parse_time(text)


class ProbeTests(unittest.TestCase):
    def test_probe_failures_preserve_error_category(self):
        cases = [(subprocess.CompletedProcess([], 1, b'', b'bad media'), 'ffprobe failed: bad media'),
                 (subprocess.CompletedProcess([], 0, b'not json', b''), 'invalid JSON'),
                 (subprocess.TimeoutExpired('ffprobe', 3), 'over 3 seconds')]
        for outcome, message in cases:
            for error in (edgecut.Unsupported, edgecut.CutFailed):
                with self.subTest(outcome=outcome, error=error), patch('edgecut.subprocess.run') as run:
                    if isinstance(outcome, Exception):
                        run.side_effect = outcome
                    else:
                        run.return_value = outcome
                    with self.assertRaisesRegex(error, message):
                        edgecut.ffprobe(['missing.mp4'], timeout=3, error=error)

    def test_nal_parser_skips_parameter_sets_and_accepts_start_code_lengths(self):
        cases = [('h264', b'\x00\x00\x00\x01\x67abc\x00\x00\x01\x65x', 5),
                 ('h264', b'\x00\x00\x01\x41x', 1),
                 ('hevc', b'\x00\x00\x01\x40x\x00\x00\x00\x01\x26x', 19),
                 ('hevc', b'\x00\x00\x01\x28x', 20),
                 ('hevc', b'\x00\x00\x01\x2ax', 21),
                 ('h264', b'\x00\x00\x01\x67x', None), ('h264', b'', None),
                 ('h264', b'\x00\x00\x01', None)]
        for codec, data, expected in cases:
            with self.subTest(codec=codec, data=data), patch('edgecut.subprocess.run') as run:
                run.return_value = subprocess.CompletedProcess([], 0, data, b'')
                self.assertEqual(edgecut.first_nal_type('source', codec, 0), expected)

    def test_nal_read_timeout_rejects_source(self):
        with patch('edgecut.subprocess.run', side_effect=subprocess.TimeoutExpired('ffmpeg', 3)):
            with self.assertRaisesRegex(edgecut.Unsupported, 'keyframe.*over 3 seconds'):
                edgecut.first_nal_type('source', 'h264', 1, timeout=3)

    def test_nal_read_failure_rejects_source(self):
        with patch('edgecut.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 1, b'', b'cannot open stream')):
            with self.assertRaisesRegex(edgecut.Unsupported, 'reading the keyframe failed: cannot open stream'):
                edgecut.first_nal_type('source', 'h264', 1)

    def test_explicit_tool_paths_and_none_defaults(self):
        custom_ffprobe = Path('/custom/bin/ffprobe')
        custom_ffmpeg = Path('/custom/bin/ffmpeg')
        with patch('edgecut.subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'{}', b'')) as run:
            edgecut.ffprobe(['clip.mp4'], ffprobe_path=custom_ffprobe)
            self.assertEqual(run.call_args.args[0][0], str(custom_ffprobe))
            edgecut.ffprobe(['clip.mp4'], ffprobe_path=None)
            self.assertEqual(run.call_args.args[0][0], 'ffprobe')
        with patch('edgecut.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 0, b'\x00\x00\x01\x65x', b'')) as run:
            self.assertEqual(edgecut.first_nal_type('source', 'h264', 0, ffmpeg_path=custom_ffmpeg), 5)
            self.assertEqual(run.call_args.args[0][0], str(custom_ffmpeg))
            self.assertEqual(edgecut.first_nal_type('source', 'h264', 0, ffmpeg_path=None), 5)
            self.assertEqual(run.call_args.args[0][0], 'ffmpeg')

    def test_first_nal_type_maps_requested_stream_or_defaults_to_first_video(self):
        with patch('edgecut.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 0, b'\x00\x00\x01\x65x', b'')) as run:
            self.assertEqual(edgecut.first_nal_type('source', 'h264', 0), 5)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index('-map') + 1], '0:v:0')
            self.assertEqual(edgecut.first_nal_type('source', 'h264', 0, stream=1), 5)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index('-map') + 1], '0:1')


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.video = {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'time_base': '1/25'}
        self.info = {'streams': [self.video], 'format': {'duration': '8'}}

    def test_invalid_ranges_rejected_before_packet_probe_or_runner(self):
        for start, end in [(-1, 3), (3, 3), (4, 3), (0, 9), (float('nan'), 3), (0, float('inf'))]:
            with self.subTest(start=start, end=end), patch('edgecut.ffprobe', return_value=self.info) as probe:
                runner = Mock()
                with self.assertRaisesRegex(edgecut.Unsupported, 'range is outside'):
                    edgecut.cut('source', start, end, '/unused', runner)
                runner.assert_not_called()
                self.assertEqual(probe.call_count, 1)

    def test_no_video_is_rejected(self):
        for streams, message in [([], 'no video'),
                                 ([dict(self.video, disposition={'attached_pic': 1})], 'no video')]:
            with self.subTest(streams=streams), patch('edgecut.ffprobe', return_value=dict(self.info, streams=streams)):
                with self.assertRaisesRegex(edgecut.Unsupported, message):
                    edgecut.plan('source', 0, 3)

    def test_rotated_video_preserves_rotation_in_smart_plan_and_commands(self):
        rot_info = {'streams': [dict(self.video, pix_fmt='yuv420p', side_data_list=[{'rotation': -90}])],
                    'format': {'duration': '8'}}
        packets = [{'pts': i, 'flags': 'K' if i % 25 == 0 else ''} for i in range(75)]
        with patch('edgecut.ffprobe', side_effect=[rot_info, {'packets': packets}]), \
                patch('edgecut.first_nal_type', return_value=5):
            p = edgecut.plan('rot.mp4', Fraction(10, 25), Fraction(60, 25))
        self.assertEqual(p['mode'], 'smart')
        self.assertEqual(p['rotation'], -90)
        edge_cmd = edgecut.edge_command('rot.mp4', p, Path('/work'), 'head', p['first_frame'], p['head_frames'], 0)
        self.assertIn('-noautorotate', edge_cmd)
        self.assertLess(edge_cmd.index('-noautorotate'), edge_cmd.index('-i'))
        mux_cmd = edgecut.mux_command('rot.mp4', p, Path('/work'), ['head', 'body', 'tail'])
        self.assertEqual(mux_cmd[mux_cmd.index('-display_rotation:v:0') + 1], '-90')
        self.assertLess(mux_cmd.index('-display_rotation:v:0'), mux_cmd.index('-i'))

    def test_missing_timestamps_and_empty_range(self):
        for payload, message in [({'packets': [{'flags': 'K'}]}, 'without timestamps'),
                                 ({'packets': []}, 'no frames in range'),
                                 ({}, 'no frames in range')]:
            with self.subTest(payload=payload), patch('edgecut.ffprobe', side_effect=[self.info, payload]):
                with self.assertRaisesRegex(edgecut.Unsupported, message):
                    edgecut.plan('source', 0, 3)

    def test_keyframe_flag_does_not_make_a_non_idr_frame_safe(self):
        packets = [{'pts': i, 'flags': 'K' if i % 25 == 0 else ''} for i in range(100)]
        with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': packets}]), \
                patch('edgecut.first_nal_type', return_value=1):
            with self.assertRaisesRegex(edgecut.Unsupported, 'fewer than two IDR'):
                edgecut.plan('source', 0, 3)

    def test_open_gop_packets_crossing_idr_boundary_are_rejected(self):
        packets = [{'pts': 0, 'flags': 'K'}, {'pts': 25, 'flags': 'K'},
                   {'pts': 24, 'flags': ''}, {'pts': 50, 'flags': 'K'}]
        with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': packets}]), \
                patch('edgecut.first_nal_type', return_value=5):
            with self.assertRaisesRegex(edgecut.Unsupported, 'open GOP'):
                edgecut.plan('source', 1, 2)

    def test_hevc_cra_open_gop_splits_around_leading_pictures(self):
        hevc_info = {
            'streams': [{**self.info['streams'][0], 'codec_name': 'hevc'}],
            'format': self.info['format'],
        }
        # Decode order with CRA keyframes at pts 25 and 50, each followed by two
        # RASL leading pictures (pts 23, 24 and 48, 49).
        packets = [
            {'pts': 0, 'flags': 'K'},
            *[{'pts': i, 'flags': ''} for i in range(1, 23)],
            {'pts': 25, 'flags': 'K'}, {'pts': 24, 'flags': ''}, {'pts': 23, 'flags': ''},
            *[{'pts': i, 'flags': ''} for i in range(26, 48)],
            {'pts': 50, 'flags': 'K'}, {'pts': 49, 'flags': ''}, {'pts': 48, 'flags': ''},
            *[{'pts': i, 'flags': ''} for i in range(51, 75)],
        ]
        with patch('edgecut.ffprobe', side_effect=[hevc_info, {'packets': packets}]), \
                patch('edgecut.first_nal_type', return_value=21):
            p = edgecut.plan('source', Fraction(10, 25), Fraction(60, 25))
        self.assertEqual(p['k1'], Fraction(25, 25))
        self.assertEqual(p['k2'], Fraction(48, 25))
        self.assertEqual(p['head_frames'], 15)  # pts 10..24
        self.assertEqual(p['body_frames'], 23)  # pts 25..47
        self.assertEqual(p['tail_frames'], 12)  # pts 48..59

    def test_attached_pic_before_video_stream_probes_selected_stream_nal(self):
        info = {
            'streams': [
                {'index': 0, 'codec_type': 'video', 'codec_name': 'mjpeg', 'disposition': {'attached_pic': 1}},
                {'index': 1, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p',
                 'time_base': '1/10', 'start_time': '0', 'duration': '5', 'disposition': {'attached_pic': 0}},
            ],
            'format': {'start_time': '0', 'duration': '5'},
        }
        packets = {'packets': [
            {'pts': 0, 'flags': 'K'}, {'pts': 5, 'flags': ''},
            {'pts': 10, 'flags': 'K'}, {'pts': 15, 'flags': ''},
            {'pts': 20, 'flags': ''}, {'pts': 25, 'flags': 'K'},
            {'pts': 30, 'flags': ''},
        ]}
        seen_maps = []

        def fake_run(command, **kwargs):
            if command[0] == 'ffprobe':
                payload = packets if '-read_intervals' in command else info
                return subprocess.CompletedProcess(command, 0, json.dumps(payload).encode(), b'')
            target = command[command.index('-map') + 1]
            seen_maps.append(target)
            if target == '0:v:0':
                return subprocess.CompletedProcess(command, 1, b'', b'Codec mjpeg is not supported by h264_mp4toannexb')
            return subprocess.CompletedProcess(command, 0, b'\x00\x00\x01\x65x', b'')

        with patch('edgecut.subprocess.run', side_effect=fake_run):
            p = edgecut.plan('cover-art.mp4', 0, 3)
        self.assertEqual(p['video']['index'], 1)
        self.assertTrue(seen_maps)
        self.assertEqual(set(seen_maps), {'0:1'})

    def test_auto_mode_falls_back_for_unsuitable_sources_and_ranges(self):
        packets = [{'pts': i, 'flags': 'K' if i == 0 else ''} for i in range(75)]
        # Unsupported codec
        mpeg4_info = {'streams': [dict(self.video, codec_name='mpeg4')], 'format': {'duration': '8'}}
        with patch('edgecut.ffprobe', side_effect=[mpeg4_info, {'packets': packets}]), \
                patch('edgecut.first_nal_type') as read_nal:
            p = edgecut.plan('xvid.avi', 0, 3, mode='auto')
        self.assertEqual(p['mode'], 'reencode')
        self.assertEqual(p['codec'], 'h264')
        self.assertEqual(p['frames'], 75)
        self.assertIn('unsupported video codec mpeg4', p['fallback_reason'])
        read_nal.assert_not_called()

        # Fewer than two safe keyframes
        with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': packets}]), \
                patch('edgecut.first_nal_type', return_value=5):
            p = edgecut.plan('short.mp4', 0, 3, mode='auto')
        self.assertEqual(p['mode'], 'reencode')
        self.assertIn('fewer than two IDR', p['fallback_reason'])

        # Open GOP crossing IDR boundary
        open_gop_packets = [{'pts': 0, 'flags': 'K'}, {'pts': 25, 'flags': 'K'},
                            {'pts': 24, 'flags': ''}, {'pts': 50, 'flags': 'K'}]
        with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': open_gop_packets}]), \
                patch('edgecut.first_nal_type', return_value=5):
            p = edgecut.plan('open.mp4', 1, 2, mode='auto')
        self.assertEqual(p['mode'], 'reencode')
        self.assertIn('open GOP', p['fallback_reason'])

    def test_reencode_mode_skips_nal_probing_and_handles_missing_packet_pts(self):
        packets = [{'pts': i, 'flags': 'K' if i % 25 == 0 else ''} for i in range(75)]
        with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': packets}]), \
                patch('edgecut.first_nal_type') as read_nal:
            p = edgecut.plan('source.mp4', 0, 3, mode='reencode')
        self.assertEqual(p['mode'], 'reencode')
        self.assertIsNone(p['fallback_reason'])
        self.assertEqual(p['frames'], 75)
        read_nal.assert_not_called()

        # AVI-style packets missing PTS but carrying DTS fall back to frame best_effort_timestamp
        avi_packets = [{'dts': i, 'flags': 'K' if i == 0 else ''} for i in range(75)]
        frames = [{'best_effort_timestamp': i + 1} for i in range(75)]
        with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': avi_packets}, {'frames': frames}]):
            p = edgecut.plan('xvid.avi', 0, 3, mode='auto')
        self.assertEqual(p['mode'], 'reencode')
        self.assertEqual(p['frames'], 74)  # pts 1..74 in [0, 75)
        self.assertEqual(p['first_frame'], Fraction(1, 25))

    def test_invalid_inputs_still_fail_in_auto_and_reencode_modes(self):
        for mode in ('auto', 'reencode'):
            with self.subTest(mode=mode):
                with patch('edgecut.ffprobe', return_value={'streams': [], 'format': {'duration': '8'}}):
                    with self.assertRaisesRegex(edgecut.Unsupported, 'no video'):
                        edgecut.plan('audio.mp4', 0, 3, mode=mode)
                with patch('edgecut.ffprobe', return_value=self.info):
                    with self.assertRaisesRegex(edgecut.Unsupported, 'range is outside'):
                        edgecut.plan('source.mp4', 1, 9, mode=mode)
                with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': []}]):
                    with self.assertRaisesRegex(edgecut.Unsupported, 'no frames in range'):
                        edgecut.plan('source.mp4', 0, 3, mode=mode)
                with patch('edgecut.ffprobe', side_effect=[self.info, {'packets': [{'flags': 'K'}]}]):
                    with self.assertRaisesRegex(edgecut.Unsupported, 'without timestamps'):
                        edgecut.plan('source.mp4', 0, 3, mode=mode)

    def test_invalid_mode_and_conflicting_rate_options_raise_value_error(self):
        with self.assertRaises(ValueError):
            edgecut.plan('source.mp4', 0, 3, mode='invalid')
        with self.assertRaises(ValueError):
            edgecut.cut('source.mp4', 0, 3, Path('/unused'), mode='invalid')
        with self.assertRaises(ValueError):
            edgecut.cut('source.mp4', 0, 3, Path('/unused'), mode='reencode', crf=20, bitrate='2M')
        with self.assertRaises(ValueError):
            edgecut.cut_many('source.mp4', [(0, 3)], Path('/unused'), mode='reencode', crf=20, bitrate='2M')


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.plan = {'head_frames': 5, 'body_frames': 40, 'tail_frames': 5,
                     'start': 0, 'end': 2, 'first_frame': 0, 'k1': Fraction(1, 5), 'k2': Fraction(9, 5)}

    def test_corrupt_frame_count_and_duration_fail_before_decode(self):
        for streams, duration, message in [([], '2', 'video frames'),
                ([{'codec_type': 'video', 'nb_read_packets': '49'}], '2', 'video frames'),
                ([{'codec_type': 'video', 'nb_read_packets': '50'}], '4', 'output lasts'),
                ([{'codec_type': 'video', 'nb_read_packets': '50'}], 'nan', 'output lasts'),
                ([{'codec_type': 'video', 'nb_read_packets': '50'}], 'N/A', 'output lasts')]:
            runner = Mock()
            with self.subTest(streams=streams, duration=duration), patch('edgecut.ffprobe', return_value={
                    'streams': streams, 'format': {'duration': duration}}):
                with self.assertRaisesRegex(edgecut.CutFailed, message):
                    edgecut.verify(self.plan, Path('clip.mp4'), runner)
                runner.assert_not_called()

    def test_decode_stderr_is_failure_even_with_success_exit(self):
        info = {'streams': [{'codec_type': 'video', 'nb_read_packets': '50'}], 'format': {'duration': '2'}}
        for result in [(0, 'corrupt frame'), (1, ''), (0, '  \n')]:
            with self.subTest(result=result), patch('edgecut.ffprobe', return_value=info):
                runner = Mock(return_value=result)
                if result == (0, '  \n'):
                    edgecut.verify(self.plan, Path('clip.mp4'), runner)
                else:
                    with self.assertRaisesRegex(edgecut.CutFailed, 'decode errors near a join'):
                        edgecut.verify(self.plan, Path('clip.mp4'), runner)

    def test_benign_muxer_warning_does_not_fail(self):
        info = {'streams': [{'codec_type': 'video', 'nb_read_packets': '50'}], 'format': {'duration': '2'},
                'packets': [{'dts': i} for i in range(50)]}
        runner = Mock(return_value=(0, 'Application provided invalid, non monotonically increasing dts to muxer in stream 0: 12 >= 12'))
        with patch('edgecut.ffprobe', return_value=info):
            edgecut.verify(self.plan, Path('clip.mp4'), runner)

    def test_strict_mode_rejects_benign_muxer_warning(self):
        info = {'streams': [{'codec_type': 'video', 'nb_read_packets': '50'}], 'format': {'duration': '2'},
                'packets': [{'dts': i} for i in range(50)]}
        runner = Mock(return_value=(0, 'Application provided invalid, non monotonically increasing dts to muxer in stream 0: 12 >= 12'))
        with patch('edgecut.ffprobe', return_value=info):
            with self.assertRaisesRegex(edgecut.CutFailed, 'decode errors near a join'):
                edgecut.verify(self.plan, Path('clip.mp4'), runner, strict=True)

    def test_strict_mode_rejects_equal_dts(self):
        info = {'streams': [{'codec_type': 'video', 'nb_read_packets': '50'}], 'format': {'duration': '2'},
                'packets': [{'dts': i} for i in [0, *range(49)]]}
        runner = Mock()
        with patch('edgecut.ffprobe', return_value=info):
            with self.assertRaisesRegex(edgecut.CutFailed, 'not strictly increasing'):
                edgecut.verify(self.plan, Path('clip.mp4'), runner, strict=True)
        runner.assert_not_called()

    def test_strict_mode_requires_dts_for_every_packet(self):
        packets = [{'dts': i} for i in range(50)]
        info = {'streams': [{'codec_type': 'video', 'nb_read_packets': '50'}], 'format': {'duration': '2'},
                'packets': packets}
        with patch('edgecut.ffprobe', return_value=info):
            edgecut.verify(self.plan, Path('clip.mp4'), Mock(return_value=(0, '')), strict=True)
        for missing in ({}, {'dts': 'N/A'}):
            packets[1] = missing
            runner = Mock(return_value=(0, ''))
            with self.subTest(missing=missing), patch('edgecut.ffprobe', return_value=info):
                with self.assertRaisesRegex(edgecut.CutFailed, 'missing DTS'):
                    edgecut.verify(self.plan, Path('clip.mp4'), runner, strict=True)
                runner.assert_not_called()
                edgecut.verify(self.plan, Path('clip.mp4'), runner)

    def test_backwards_packet_timestamps_fail_before_decode(self):
        info = {'streams': [{'codec_type': 'video', 'nb_read_packets': '50'}], 'format': {'duration': '2'},
                'packets': [{'dts': i} for i in [1, 0, *range(2, 50)]]}
        runner = Mock()
        with patch('edgecut.ffprobe', return_value=info):
            with self.assertRaisesRegex(edgecut.CutFailed, 'timestamps go backwards'):
                edgecut.verify(self.plan, Path('clip.mp4'), runner)
        runner.assert_not_called()

    def test_empty_copied_body_is_failure(self):
        for payload in ({'packets': []}, {}):
            with self.subTest(payload=payload), patch('edgecut.ffprobe', return_value=payload):
                with self.assertRaisesRegex(edgecut.CutFailed, 'copied body is empty'):
                    edgecut.body_timing(Path('/unused'))


class MuxTests(unittest.TestCase):
    def test_chapters_are_dropped_explicitly(self):
        plan = {'codec': 'h264', 'audio': None, 'head_seek': Fraction(0), 'end': Fraction(2),
                'start': Fraction(0), 'first_frame': Fraction(0), 'video': {'index': 0}}
        command = edgecut.mux_command('source.mp4', plan, Path('/work'), ['body'])
        self.assertIn('-map_chapters', command)
        self.assertEqual(command[command.index('-map_chapters') + 1], '-1')

    def test_reencode_command_and_encoder_options(self):
        plan = {
            'mode': 'reencode', 'codec': 'h264', 'audio': None,
            'head_seek': Fraction(0), 'start': Fraction(0), 'end': Fraction(2),
            'first_frame': Fraction(0), 'frames': 50,
            'video': {'index': 0, 'time_base': '1/25', 'profile': 'High 10', 'pix_fmt': 'yuv420p10le'},
        }
        default_cmd = edgecut.reencode_command('source.mp4', plan, Path('/work'))
        self.assertIn('-crf', default_cmd)
        self.assertEqual(default_cmd[default_cmd.index('-crf') + 1], '23')
        self.assertEqual(default_cmd[default_cmd.index('-preset') + 1], 'veryfast')
        self.assertEqual(default_cmd[default_cmd.index('-pix_fmt') + 1], 'yuv420p')
        self.assertNotIn('-profile:v', default_cmd)
        self.assertNotIn('-b:v', default_cmd)

        bitrate_cmd = edgecut.reencode_command('source.mp4', plan, Path('/work'), preset='fast', bitrate='1500k')
        self.assertNotIn('-crf', bitrate_cmd)
        self.assertEqual(bitrate_cmd[bitrate_cmd.index('-b:v') + 1], '1500k')
        self.assertEqual(bitrate_cmd[bitrate_cmd.index('-preset') + 1], 'fast')

        crf_cmd = edgecut.reencode_command('source.mp4', plan, Path('/work'), crf=18, preset='medium')
        self.assertEqual(crf_cmd[crf_cmd.index('-crf') + 1], '18')
        self.assertEqual(crf_cmd[crf_cmd.index('-preset') + 1], 'medium')

        audio_plan = {
            **plan,
            'video': {**plan['video'], 'color_range': 'tv', 'color_space': 'bt709'},
            'audio': {'index': 1, 'codec_name': 'pcm_s16le', 'time_base': '1/48000'},
        }
        audio_cmd = edgecut.reencode_command('source.mkv', audio_plan, Path('/work'))
        self.assertEqual(audio_cmd[audio_cmd.index('-color_range') + 1], 'tv')
        self.assertEqual(audio_cmd[audio_cmd.index('-colorspace') + 1], 'bt709')
        self.assertEqual(audio_cmd[audio_cmd.index('-c:a') + 1], 'aac')
        self.assertIn('-af', audio_cmd)

    def test_verify_supports_reencode_plan(self):
        plan = {'mode': 'reencode', 'frames': 50, 'start': Fraction(0), 'end': Fraction(2), 'first_frame': Fraction(0)}
        info = {'streams': [{'codec_type': 'video', 'nb_read_packets': '50'}],
                'format': {'duration': '2'}, 'packets': [{'dts': i} for i in range(50)]}
        runner = Mock(return_value=(0, ''))
        with patch('edgecut.ffprobe', return_value=info):
            edgecut.verify(plan, Path('clip.mp4'), runner, strict=True)
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd.count('-i'), 1)


class FallbackTests(unittest.TestCase):
    def test_hevc_hvc1_decode_failure_retries_with_hev1(self):
        plan = {'codec': 'hevc', 'head_frames': 1, 'body_frames': 1, 'tail_frames': 1,
                'first_frame': Fraction(0), 'k1': Fraction(0), 'k2': Fraction(1)}
        run = Mock(return_value=(0, ''))
        run.parallel_safe = False
        mux = Mock(side_effect=lambda source, p, work, parts, tag=None, **_: ['mux', tag or 'hvc1'])
        verify = Mock(side_effect=[edgecut.CutFailed('decode errors near a join: bad RPS'), None])
        with patch.multiple(edgecut,
                            plan=Mock(return_value=plan),
                            body_command=Mock(return_value=['body']),
                            body_timing=Mock(return_value=(0, 0)),
                            edge_delays=Mock(return_value=(0, 0)),
                            edge_command=Mock(return_value=['edge']),
                            mux_command=mux,
                            verify=verify):
            edgecut.cut('source.mp4', 0, 1, Path('/work'), run=run)
        self.assertEqual(mux.call_count, 2)
        self.assertIsNone(mux.call_args_list[0].kwargs.get('tag'))
        self.assertEqual(mux.call_args_list[1].kwargs['tag'], 'hev1')
        self.assertEqual(verify.call_count, 2)

    def test_h264_decode_failure_is_not_retried(self):
        plan = {'codec': 'h264', 'head_frames': 1, 'body_frames': 1, 'tail_frames': 1,
                'first_frame': Fraction(0), 'k1': Fraction(0), 'k2': Fraction(1)}
        run = Mock(return_value=(0, ''))
        run.parallel_safe = False
        mux = Mock(return_value=['mux'])
        with patch.multiple(edgecut,
                            plan=Mock(return_value=plan),
                            body_command=Mock(return_value=['body']),
                            body_timing=Mock(return_value=(0, 0)),
                            edge_delays=Mock(return_value=(0, 0)),
                            edge_command=Mock(return_value=['edge']),
                            mux_command=mux,
                            verify=Mock(side_effect=edgecut.CutFailed('decode errors near a join'))):
            with self.assertRaisesRegex(edgecut.CutFailed, 'decode errors'):
                edgecut.cut('source.mp4', 0, 1, Path('/work'), run=run)
        self.assertEqual(mux.call_count, 1)


class WorkPathTests(unittest.TestCase):
    def test_batch_checks_later_ranges_before_starting_any_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            folder = work / 'cut-001'
            folder.mkdir()
            source = folder / 'clip.mp4'
            source.write_bytes(b'original source')
            with patch('edgecut.plan') as plan:
                with self.assertRaisesRegex(edgecut.CutFailed, 'source and output must be different'):
                    edgecut.cut_many(source, [(0, 2), (2, 4)], work, jobs=2)
            plan.assert_not_called()
            self.assertEqual(source.read_bytes(), b'original source')

    def test_cut_rejects_intermediate_files_that_alias_the_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source = work / 'source.mp4'
            source.write_bytes(b'original source')
            (work / 'head.ts').symlink_to(source)
            os.link(source, work / 'tail.ts')
            for name in ('head.ts', 'tail.ts'):
                with self.subTest(name=name), patch('edgecut.plan') as plan:
                    with self.assertRaisesRegex(edgecut.CutFailed, 'source and output must be different'):
                        edgecut.cut(source, 0, 2, work)
                    plan.assert_not_called()
                (work / name).unlink()
            self.assertEqual(source.read_bytes(), b'original source')


    def test_cut_rejects_work_directory_with_pipe_character(self):
        with patch('edgecut.plan') as plan:
            with self.assertRaisesRegex(edgecut.CutFailed, r'must not contain "\|"'):
                edgecut.cut('source.mp4', 0, 2, Path('/tmp/work|bad'))
        plan.assert_not_called()


class CommandLineTests(unittest.TestCase):
    def test_source_cannot_be_overwritten_via_same_path_or_alias(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.mp4'
            source.write_bytes(b'original source')
            symlink, hardlink = Path(folder) / 'symbolic.mp4', Path(folder) / 'hard.mp4'
            symlink.symlink_to(source)
            os.link(source, hardlink)
            for output in [source, source.parent / '.' / source.name, symlink, hardlink]:
                with self.subTest(output=output), patch('edgecut.cut') as cut, redirect_stderr(io.StringIO()):
                    self.assertEqual(edgecut.main([str(source), '0', '3', str(output)]), 1)
                    cut.assert_not_called()
                    self.assertEqual(source.read_bytes(), b'original source')

    def test_failures_preserve_existing_output_and_clean_work_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'existing.mp4'
            output.write_bytes(b'existing file')
            for error, status in [(edgecut.Unsupported('short clip'), 2),
                                  (edgecut.CutFailed('encode failed'), 1), (OSError('missing ffmpeg'), 1)]:
                workdirs = []
                def fail(source, start, end, work, *callbacks, **kwargs):
                    workdirs.append(Path(work))
                    (Path(work) / 'partial.ts').write_bytes(b'partial')
                    raise error
                with self.subTest(error=error), patch('edgecut.cut', side_effect=fail), redirect_stderr(io.StringIO()):
                    self.assertEqual(edgecut.main(['source.mp4', '0', '3', str(output)]), status)
                self.assertEqual(output.read_bytes(), b'existing file')
                self.assertTrue(workdirs)
                self.assertTrue(all(not path.exists() for path in workdirs))

    def test_strict_flag_is_forwarded_to_cut(self):
        with tempfile.TemporaryDirectory() as folder:
            source, output = Path(folder) / 'source.mp4', Path(folder) / 'clip.mp4'
            source.write_bytes(b'source')
            with patch('edgecut.cut', return_value=source) as cut, redirect_stderr(io.StringIO()):
                self.assertEqual(edgecut.main(['--strict', str(source), '0', '3', str(output)]), 0)
            self.assertTrue(cut.call_args.kwargs['strict'])

    def test_mode_and_reencode_flags_are_forwarded_and_validated(self):
        with tempfile.TemporaryDirectory() as folder:
            source, output = Path(folder) / 'source.mp4', Path(folder) / 'clip.mp4'
            source.write_bytes(b'source')
            with patch('edgecut.cut', return_value=source) as cut, redirect_stderr(io.StringIO()):
                self.assertEqual(edgecut.main(['--mode', 'auto', '--crf', '20', '--preset', 'fast',
                                               str(source), '0', '3', str(output)]), 0)
            self.assertEqual(cut.call_args.kwargs['mode'], 'auto')
            self.assertEqual(cut.call_args.kwargs['crf'], '20')
            self.assertEqual(cut.call_args.kwargs['preset'], 'fast')
            self.assertIsNone(cut.call_args.kwargs['bitrate'])

            with patch('edgecut.cut', return_value=source) as cut, redirect_stderr(io.StringIO()):
                self.assertEqual(edgecut.main(['--mode', 'reencode', '--bitrate', '2M',
                                               '--ffmpeg', '/custom/bin/ffmpeg', '--ffprobe', '/custom/bin/ffprobe',
                                               str(source), '0', '3', str(output)]), 0)
            self.assertEqual(cut.call_args.kwargs['mode'], 'reencode')
            self.assertEqual(cut.call_args.kwargs['bitrate'], '2M')
            self.assertEqual(cut.call_args.kwargs['ffmpeg_path'], '/custom/bin/ffmpeg')
            self.assertEqual(cut.call_args.kwargs['ffprobe_path'], '/custom/bin/ffprobe')

            with patch('edgecut.cut') as cut, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                edgecut.main(['--mode', 'reencode', '--crf', '20', '--bitrate', '2M',
                              str(source), '0', '3', str(output)])
            self.assertEqual(raised.exception.code, 2)
            cut.assert_not_called()

    def test_invalid_arguments_do_not_start_cut(self):
        with patch('edgecut.cut') as cut:
            for args in [[], ['source', 'bad', '2', 'out'], ['source', '0', '2', 'out', '--unknown']]:
                with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                    edgecut.main(args)
                self.assertEqual(raised.exception.code, 2)
            cut.assert_not_called()

    def test_version_and_help_do_not_require_ffmpeg(self):
        with patch('edgecut.cut') as cut:
            for flag, expected in [('--version', f'edgecut {edgecut.__version__}'), ('--help', 'source start end output')]:
                out = io.StringIO()
                with self.subTest(flag=flag), redirect_stdout(out), self.assertRaises(SystemExit) as raised:
                    edgecut.main([flag])
                self.assertEqual(raised.exception.code, 0)
                self.assertIn(expected, out.getvalue())
            cut.assert_not_called()

    def test_interrupted_final_copy_preserves_existing_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.mp4"
            rendered = root / "rendered.mp4"
            output = root / "output.mp4"
            source.write_bytes(b"source")
            rendered.write_bytes(b"new output")
            output.write_bytes(b"old output")

            def interrupted_copy(src, dst):
                Path(dst).write_bytes(b"partial output")
                raise OSError("simulated disk full")

            with patch("edgecut.cut", return_value=rendered), \
                    patch("edgecut.shutil.copyfile", side_effect=interrupted_copy), \
                    redirect_stderr(io.StringIO()):
                status = edgecut.main([str(source), "0", "3", str(output)])

            self.assertEqual(status, 1)
            self.assertEqual(output.read_bytes(), b"old output")
            self.assertCountEqual(root.iterdir(), [source, rendered, output])


    def test_directory_output_fails_before_starting_cut(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'source.mp4'
            source.write_bytes(b'source')
            out_dir = root / 'outdir'
            out_dir.mkdir()
            with patch('edgecut.cut') as cut, redirect_stderr(io.StringIO()):
                status = edgecut.main([str(source), '0', '3', str(out_dir)])
            self.assertEqual(status, 1)
            cut.assert_not_called()


if __name__ == '__main__':
    unittest.main()
