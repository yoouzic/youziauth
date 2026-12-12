import unittest
from unittest import mock

import windows_tray
from windows_tray import TrayStatus, WindowsTrayIcon


class TrayIconTests(unittest.TestCase):
    def setUp(self):
        win32 = mock.patch.multiple(
            windows_tray, is_supported=lambda: True, user32=mock.DEFAULT,
            shell32=mock.DEFAULT, kernel32=mock.DEFAULT, ctypes=mock.DEFAULT,
            WNDCLASSW=mock.DEFAULT, WNDPROC=mock.DEFAULT, wintypes=mock.DEFAULT,
        )
        api = win32.start()
        self.addCleanup(win32.stop)
        self.user32 = api["user32"]
        self.user32.RegisterWindowMessageW.return_value = 0xC010
        self.user32.CreateWindowExW.return_value = 11
        self.user32.GetMessageW.return_value = 0
        self.notify = api["shell32"].Shell_NotifyIconW
        self.notify.return_value = True
        self.tray = WindowsTrayIcon(mock.Mock(), TrayStatus.ONLINE, "正常")
        self.tray._notify_data = mock.Mock()
        self.tray._message_loop()

    def commands(self):
        return [call.args[0] for call in self.notify.call_args_list]

    def taskbar_created(self):
        self.user32.RegisterWindowMessageW.assert_called_once_with("TaskbarCreated")
        self.tray._handle_message(11, 0xC010, 0, 0)

    def test_idle_ticks_skip_icon_work_until_status_or_detail_changes(self):
        tray = self.tray
        for _ in range(3600):
            tray.update(TrayStatus.ONLINE, "正常")
        tray._notify_data.assert_called_once_with()
        tray.update(TrayStatus.ONLINE, "已连接")
        tray.update(TrayStatus.CHECKING, "已连接")
        self.assertEqual(self.commands(), [tray.NIM_ADD, tray.NIM_MODIFY, tray.NIM_MODIFY])

    def test_failed_modify_is_retried_then_deduplicated(self):
        tray = self.tray
        self.notify.side_effect = [False, True]
        for _ in range(3):
            tray.update(TrayStatus.ERROR, "异常")
        self.assertEqual(self.commands(), [tray.NIM_ADD, tray.NIM_MODIFY, tray.NIM_MODIFY])

    def test_explorer_restart_restores_latest_requested_status_even_after_failed_modify(self):
        tray = self.tray
        self.notify.side_effect = [False, True]
        tray.update(TrayStatus.OFFLINE, "已断开")
        self.taskbar_created()
        self.assertEqual((tray.status, tray.detail), (TrayStatus.OFFLINE, "已断开"))
        tray.update(TrayStatus.OFFLINE, "已断开")
        self.assertEqual(self.commands(), [tray.NIM_ADD, tray.NIM_MODIFY, tray.NIM_ADD])

    def test_repeated_taskbar_message_can_refresh_an_existing_icon(self):
        tray = self.tray
        self.notify.side_effect = [False, True]
        self.taskbar_created()
        tray.update(TrayStatus.ONLINE, "正常")
        self.assertEqual(self.commands(), [tray.NIM_ADD, tray.NIM_ADD, tray.NIM_MODIFY])

    def test_failed_recovery_is_retried_on_next_tick(self):
        tray = self.tray
        self.notify.side_effect = [False, False, True]
        self.taskbar_created()
        tray.update(TrayStatus.ONLINE, "正常")
        tray.update(TrayStatus.ONLINE, "正常")
        self.assertEqual(self.commands(), [tray.NIM_ADD, tray.NIM_ADD, tray.NIM_MODIFY, tray.NIM_ADD])

    def test_restart_and_updates_during_shutdown_cannot_restore_removed_icon(self):
        tray = self.tray
        tray.stop()
        self.user32.PostMessageW.assert_called_once_with(11, tray.WM_CLOSE, 0, 0)
        self.taskbar_created()
        tray.update(TrayStatus.CHECKING)
        tray._handle_message(11, tray.WM_CLOSE, 0, 0)
        self.user32.DestroyWindow.assert_called_once_with(11)
        self.assertEqual(self.commands(), [tray.NIM_ADD, tray.NIM_DELETE])


if __name__ == "__main__":
    unittest.main()
