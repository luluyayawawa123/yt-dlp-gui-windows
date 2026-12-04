"""模拟实际 SABR 卡流和 Token 无效报错，验证恢复分支；不联网下载媒体。"""
import unittest
from unittest.mock import patch

from src.core.downloader import Downloader
from src.core.youtube_recovery import classify_youtube_failure, failure_advice
from test_media_token_rounds import FakeProcess
from test_playlist_media_rounds import FakeWindow


STALL = 'ERROR: Stream stalled; no activity detected in 3 consecutive requests'
MEDIA_403 = 'ERROR: unable to download video data: HTTP Error 403: Forbidden'
TOKEN_INVALID = ('ERROR: This stream requires a GVS PO Token to continue '
                 'and the one provided is invalid')
MEDIA_ERRORS = ((STALL, 'sabr_stalled'), (TOKEN_INVALID, 'sabr_token_invalid'),
                (MEDIA_403, 'media_403'))


class SabrRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.downloader = Downloader()
        self.process = FakeProcess(
            task_id='Task-1', url='https://youtu.be/Qryi1_-NiYs',
            working_directory='output', title='Example', title_set=True,
            command_args=['yt-dlp.exe', '--extractor-args',
                          'youtubepot-bgutilscript:server_home=server',
                          '-f', 'bv+ba', '-o', 'same.%(ext)s'],
            media_round=1, media_attempt=1, retry_count=0,
            saw_download_progress=True,
        )
        self.downloader.processes = [self.process]
        self.downloader._create_download_process = lambda **kw: FakeProcess(
            task_id=kw['task_id'], url=kw['url'], command_args=kw['args'],
            working_directory=kw['output_path'],
        )
        self.messages = []
        self.downloader.recovery_updated.connect(lambda task, msg: self.messages.append(msg))

    def test_exact_stall_is_classified_but_generic_stall_text_is_not(self):
        self.assertEqual(classify_youtube_failure('', STALL), 'sabr_stalled')
        self.assertIsNone(classify_youtube_failure('', 'debug: stream is stalled'))
        self.assertEqual(classify_youtube_failure('', 'ERROR: LOGIN_REQUIRED\n' + STALL), 'login_required')
        self.assertIn('SABR', failure_advice('sabr_stalled'))

    def test_token_invalid_is_classified_without_matching_generic_token_errors(self):
        for output, error in (('', TOKEN_INVALID), (TOKEN_INVALID, ''), (
            'WARNING: [sabr:stream] Got error: ' + TOKEN_INVALID[7:] + '. Retrying (5/5)...',
            'yt_dlp.extractor.youtube._streaming.sabr.exceptions.PoTokenError: ' + TOKEN_INVALID[7:],
        )):
            self.assertEqual(classify_youtube_failure(output, error), 'sabr_token_invalid')
        self.assertIsNone(classify_youtube_failure('', 'ERROR: invalid token'))
        self.assertEqual(classify_youtube_failure('LOGIN_REQUIRED', TOKEN_INVALID), 'login_required')
        self.assertIn('PO Token', failure_advice('sabr_token_invalid'))

    def test_normal_media_failures_share_24_attempts_and_five_refreshes(self):
        process = self.process
        original_args = process.property('command_args')
        with patch('src.core.downloader.invalidate_cached_youtube_pot', return_value=(True, '')) as clear:
            for index in range(23):
                error, expected_reason = MEDIA_ERRORS[index % len(MEDIA_ERRORS)]
                reason = self.downloader._get_youtube_recovery_reason(process, '', error)
                self.assertEqual(reason, expected_reason)
                self.assertTrue(self.downloader._restart_process(process, reason))
                process = self.downloader.processes[0]
                self.assertEqual(process.args, original_args[1:])
                self.assertFalse(process.property('subtitle_only_retry'))
                process.setProperty('saw_download_progress', True)
            self.assertEqual((process.property('media_round'), process.property('media_attempt')), (6, 4))
            self.assertIsNone(self.downloader._get_youtube_recovery_reason(process, '', STALL))
            self.assertIsNone(self.downloader._get_youtube_recovery_reason(process, '', MEDIA_403))
            self.assertIsNone(self.downloader._get_youtube_recovery_reason(process, '', TOKEN_INVALID))
            self.assertEqual(clear.call_count, 5)
            clear.assert_called_with('Qryi1_-NiYs')
        self.assertIn('流传输停滞', self.messages[0])
        self.assertNotIn('403', self.messages[0])
        self.assertIn('SABR Token 无效', self.messages[1])
        self.assertNotIn('403', self.messages[1])

    def test_normal_cancel_and_cache_failure_do_not_start_retry(self):
        self.process.setProperty('cancel_requested', True)
        with patch('src.core.downloader.invalidate_cached_youtube_pot') as clear:
            self.assertIsNone(self.downloader._get_youtube_recovery_reason(self.process, '', STALL))
            self.assertFalse(self.downloader._restart_process(self.process, 'sabr_stalled'))
            clear.assert_not_called()
        self.process.setProperty('cancel_requested', False)
        self.process.setProperty('media_attempt', 4)
        with patch('src.core.downloader.invalidate_cached_youtube_pot', return_value=(False, '缓存失败')):
            self.assertFalse(self.downloader._restart_process(self.process, 'sabr_stalled'))
        self.assertEqual(self.downloader.processes, [self.process])

    def test_normal_final_failure_has_short_stall_message(self):
        message = self.downloader._format_platform_error(STALL, 'youtube', '', 1)
        self.assertEqual(message, 'SABR 流传输停滞')

    def test_normal_token_failure_cancel_and_cache_failure_stop(self):
        self.process.setProperty('cancel_requested', True)
        with patch('src.core.downloader.invalidate_cached_youtube_pot') as clear:
            self.assertIsNone(self.downloader._get_youtube_recovery_reason(self.process, '', TOKEN_INVALID))
            self.assertFalse(self.downloader._restart_process(self.process, 'sabr_token_invalid'))
            clear.assert_not_called()
        self.process.setProperty('cancel_requested', False)
        self.process.setProperty('media_attempt', 4)
        with patch('src.core.downloader.invalidate_cached_youtube_pot', return_value=(False, '缓存失败')):
            self.assertFalse(self.downloader._restart_process(self.process, 'sabr_token_invalid'))
        self.assertEqual(self.downloader.processes, [self.process])
        self.assertEqual(self.downloader._format_platform_error(TOKEN_INVALID, 'youtube', '', 1),
                         'SABR Token 无效')

    def test_playlist_media_failures_share_limit_refresh_and_reset(self):
        window = FakeWindow()
        callbacks = []
        with patch('gui.playlist_window.QTimer.singleShot', side_effect=lambda delay, cb: callbacks.append(cb)):
            for index in range(23):
                window._last_process_error = MEDIA_ERRORS[index % len(MEDIA_ERRORS)][0]
                window.download_finished(1, None)
                self.assertEqual(len(callbacks), 1)
                callbacks.pop()()
            self.assertEqual((window._media_round, window._media_attempt), (6, 4))
            self.assertEqual(sum(args['refresh_pot_cache'] for args in window.starts), 5)
            self.assertTrue(all(not args['subtitle_only'] for args in window.starts))
            self.assertIn('流传输停滞', window.logs[0])
            self.assertIn('SABR Token 无效', window.logs[1])
            self.assertNotIn('403', window.logs[1])
            window._last_process_error = TOKEN_INVALID
            window.download_finished(1, None)
            self.assertFalse(callbacks)
            self.assertEqual(len(window.failures), 1)
            self.assertEqual(window.failures[0][1], 'sabr_token_invalid')
            self.assertEqual(window._playlist_item_index, 1)
            self.assertEqual((window._media_round, window._media_attempt), (1, 1))

    def test_playlist_cancel_blocks_scheduled_stall_retry(self):
        window = FakeWindow()
        window._last_process_error = STALL
        callbacks = []
        with patch('gui.playlist_window.QTimer.singleShot', side_effect=lambda delay, cb: callbacks.append(cb)):
            window.download_finished(1, None)
        window._cancel_requested = True
        callbacks.pop()()
        self.assertFalse(window.starts)

    def test_playlist_cancel_blocks_scheduled_token_retry(self):
        window = FakeWindow()
        window._last_process_error = TOKEN_INVALID
        callbacks = []
        with patch('gui.playlist_window.QTimer.singleShot', side_effect=lambda delay, cb: callbacks.append(cb)):
            window.download_finished(1, None)
        window._cancel_requested = True
        callbacks.pop()()
        self.assertFalse(window.starts)


if __name__ == '__main__':
    unittest.main()
