from PyQt6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, 
                           QPushButton, QLineEdit, QLabel, QMessageBox, QTextEdit, QHBoxLayout, QFileDialog, QComboBox, QCheckBox, QDialog,
                           QStyle, QSizePolicy, QApplication)
from PyQt6.QtCore import Qt, QProcess, QProcessEnvironment, QSignalBlocker, QTimer, pyqtSignal
from PyQt6.QtGui import QIcon
from .saved_urls_dialog import SavedURLsDialog
from .subtitle_selector import SubtitleSelectorCheckBox
from core.youtube_pot import invalidate_cached_youtube_pot, prewarm_youtube_pot
from core.youtube_recovery import (
    MAX_YOUTUBE_RECOVERY_RETRIES,
    MAX_MEDIA_TOKEN_ROUNDS,
    MAX_MEDIA_ATTEMPTS_PER_ROUND,
    MEDIA_RECOVERY_FAILURES,
    RECOVERY_MESSAGES,
    classify_youtube_failure,
    extract_failure_detail,
    failure_advice,
    failure_title,
    recovery_total_attempts,
    should_retry_youtube_failure,
    should_retry_subtitle_probe,
    next_media_attempt,
)
from core.playlist_download import (
    PLAYLIST_CLIENT,
    SUBTITLE_ONLY_MAX_ATTEMPTS,
    build_playlist_item_args,
    parse_playlist_metadata,
    playlist_client_requires_cookies,
    playlist_client_requires_pot,
    safe_playlist_folder_name,
    should_retry_subtitle_only_failure,
)
from core.subtitle_selection import (
    build_subtitle_download_args,
    build_subtitle_only_retry_args,
    build_subtitle_probe_args,
    parse_subtitle_metadata,
    select_subtitle_languages,
)
import os
import logging
import re
import requests
import subprocess
from bs4 import BeautifulSoup
from pathlib import Path
import threading


SUBTITLE_RETRY_DELAY_MS = 1500

class PlaylistWindow(QMainWindow):
    youtube_prewarm_finished = pyqtSignal(bool, str)
    playlist_extraction_finished = pyqtSignal(bool, object, str)
    playlist_extraction_retry = pyqtSignal(str)
    subtitle_probe_finished = pyqtSignal(str, object, str)

    def __init__(self, config, parent=None):
        super().__init__()
        self.config = config
        self.parent_window = parent
        self.process = None
        self._pending_download_start = None
        self._active_download_start = None
        self._prewarm_in_progress = False
        self._playlist_extraction_in_progress = False
        self._playlist_extract_process = None
        self._subtitle_probe_process = None
        self._subtitle_probe_in_progress = False
        self._playlist_metadata = None
        self._playlist_item_index = 0
        self._item_recovery_count = 0
        self._media_round = 1
        self._media_attempt = 1
        self._subtitle_recovery_count = 0
        self._process_subtitle_only = False
        self._process_is_subtitle_retry = False
        self._saw_download_progress = False
        self._cancel_requested = False
        self._last_process_output = ""
        self._last_process_error = ""
        self._output_auto_scroll = True
        self.youtube_prewarm_finished.connect(self._handle_youtube_prewarm_finished)
        self.playlist_extraction_finished.connect(self._handle_playlist_extraction_finished)
        self.playlist_extraction_retry.connect(self._handle_playlist_extraction_retry)
        self.subtitle_probe_finished.connect(self._handle_subtitle_probe_finished)
        self._reset_download_tracking()
        self.setup_ui()
        
    def setup_ui(self):
        """设置界面"""
        # 获取应用程序实例和版本号
        app = QApplication.instance()
        version = app.applicationVersion()
        self.setWindowTitle(f"播放列表/频道下载模式 v{version}")
        self.setMinimumSize(700, 500)
        self.setMaximumWidth(800)  # 限制最大宽度
        self.resize(700, 650)
        
        # 设置窗口图标
        self.set_window_icon()
        
        # 创建中心部件
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)
        layout.setContentsMargins(10, 10, 10, 10)  # 设置边距

        self.header_status_label = QLabel(central_widget)
        self.header_status_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        self.header_status_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.header_status_label.setStyleSheet("""
            QLabel {
                color: #0288D1;
                font-size: 9pt;
                font-weight: 500;
                padding: 0 2px;
                background: transparent;
            }
        """)
        self.header_status_label.hide()
        
        # URL输入区域改为组合布局
        url_layout = QHBoxLayout()
        
        # URL输入框左侧添加下拉按钮
        self.url_combo = QComboBox()
        self.url_combo.setEditable(True)
        self.url_combo.setMaximumWidth(600)  # 限制下拉框最大宽度
        self.url_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.url_combo.setPlaceholderText("请输入播放列表或频道URL")
        
        # 加载保存的URL和标题
        saved_items = self.config.config.get('saved_playlists', [])
        for item in saved_items:
            self.url_combo.addItem(f"{item['title']} - {item['url']}", item['url'])
        
        # 添加收藏按钮
        self.save_url_button = QPushButton()
        self.save_url_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton))
        self.save_url_button.setToolTip("保存当前URL到收藏夹")
        self.save_url_button.clicked.connect(self.save_current_url)
        
        # 添加管理按钮
        self.manage_urls_button = QPushButton()
        self.manage_urls_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_FileDialogDetailedView))
        self.manage_urls_button.setToolTip("管理收藏的URL")
        self.manage_urls_button.clicked.connect(self.manage_saved_urls)
        
        url_layout.addWidget(self.url_combo)
        url_layout.addWidget(self.save_url_button)
        url_layout.addWidget(self.manage_urls_button)
        layout.addLayout(url_layout)
        
        # 下载位置选择区域
        location_layout = QHBoxLayout()
        location_label = QLabel("下载位置:")
        self.location_input = QLineEdit()
        
        # 从配置中加载保存的下载路径
        saved_path = self.config.config.get('download_path', '')
        if saved_path and os.path.exists(saved_path):
            self.location_input.setText(saved_path)
        else:
            # 默认使用用户下载文件夹
            self.location_input.setText(os.path.join(os.path.expanduser("~"), "Downloads"))
        
        self.browse_button = QPushButton("浏览...")
        self.browse_button.clicked.connect(self.browse_location)
        
        location_layout.addWidget(location_label)
        location_layout.addWidget(self.location_input)
        location_layout.addWidget(self.browse_button)
        layout.addLayout(location_layout)
        
        # 画质选择区域 (独立的布局)
        quality_layout = QHBoxLayout()
        quality_label = QLabel("画质选择:")
        self.quality_combo = QComboBox()
        self.quality_combo.addItems([
            "最高画质",
            "最高画质MP4",
            "4K MP4",
            "1080P MP4",
            "480P MP4",
            "仅MP3音频"
        ])
        saved_quality = self.config.config.get('quality_index', 0)
        if 0 <= saved_quality <= 5:
            self.quality_combo.setCurrentIndex(saved_quality)
        self.quality_combo.currentIndexChanged.connect(self._save_quality_setting)
        self.config.quality_index_changed.connect(self._sync_quality_setting)
        quality_layout.addWidget(quality_label)
        quality_layout.addWidget(self.quality_combo)

        # 添加字幕下载选项
        self.subtitle_checkbox = SubtitleSelectorCheckBox(
            "下载字幕(.srt格式)",
            self.config,
            subtitle_only_config_key="playlist_subtitle_only",
        )
        quality_layout.addWidget(self.subtitle_checkbox)

        quality_layout.addStretch()  # 添加弹性空间
        layout.addLayout(quality_layout)  # 添加画质选择布局
        
        # 断点续传选项
        archive_layout = QHBoxLayout()
        self.archive_checkbox = QCheckBox("跳过曾经下载过的视频")
        self.archive_checkbox.setChecked(True)  # 默认勾选
        archive_layout.addWidget(self.archive_checkbox)

        # 网络稳健重试（播放列表模式专用）
        self.resilient_retry_checkbox = QCheckBox("网络稳健重试（推荐）")
        self.resilient_retry_checkbox.setChecked(
            self.config.config.get('playlist_resilient_retry', True)
        )
        self.resilient_retry_checkbox.setToolTip(
            "额外启用请求和分片退避重试；403、DNS 和 PO Token 故障的自动恢复始终开启"
        )
        self.resilient_retry_checkbox.stateChanged.connect(self._save_resilient_retry_setting)
        archive_layout.addWidget(self.resilient_retry_checkbox)
        archive_layout.addStretch()
        layout.addLayout(archive_layout)
        
        # 添加说明文字
        archive_tip = QLabel(
            "说明：勾选此选项后，程序会记住已经下载过的视频，下次下载相同的播放列表时会自动跳过这些视频。\n"
            "适用于订阅更新的播放列表。若取消勾选，软件将尝试重新下载所有视频。\n"
            "下载记录保存在程序目录下的 downloaded_videos_list.txt 文件中，如需清空下载记录可以手动删除该文件"
        )
        archive_tip.setStyleSheet("""
            QLabel {
                color: #666666;
                font-size: 12px;
                padding: 5px;
                background: #F8F8F8;
                border-radius: 4px;
            }
        """)
        archive_tip.setWordWrap(True)  # 允许文字换行
        layout.addWidget(archive_tip)
        
        # 下载按钮
        self.download_button = QPushButton("开始下载")
        self.download_button.clicked.connect(self.start_download)
        layout.addWidget(self.download_button)

        # 次级按钮行：返回
        secondary_button_layout = QHBoxLayout()
        secondary_button_layout.setContentsMargins(0, 0, 0, 0)
        secondary_button_layout.setSpacing(8)

        self.back_button = QPushButton("返回普通下载")
        self.back_button.clicked.connect(self.back_to_main)
        secondary_button_layout.addWidget(self.back_button)

        layout.addLayout(secondary_button_layout)
        
        # 状态显示区域
        status_layout = QVBoxLayout()  # 垂直布局
        status_layout.setSpacing(1)  # 减小垂直间距
        
        # 统一的标签样式 - 减小行高和内边距
        label_style = """
            QLabel {
                font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI";
                font-size: 12px;
                padding: 1px 0;  /* 减小上下内边距 */
                color: #333333;
                line-height: 1.0;  /* 减小行高 */
                margin: 0px;  /* 移除外边距 */
            }
        """
        
        # 第一行：显示当前文件名
        self.filename_label = QLabel()
        self.filename_label.setStyleSheet(label_style)
        status_layout.addWidget(self.filename_label)
        
        # 第二行：显示当前下载第几个
        self.total_progress_label = QLabel()
        self.total_progress_label.setStyleSheet(label_style)
        status_layout.addWidget(self.total_progress_label)
        
        # 第三行：显示下载进度和速度
        self.status_label = QLabel()
        self.status_label.setStyleSheet(label_style)
        status_layout.addWidget(self.status_label)
        
        layout.addLayout(status_layout)
        
        # 输出显示区域 - 调整行高和内边距
        self.output_text = QTextEdit()
        self.output_text.setReadOnly(True)
        self.output_text.setStyleSheet("""
            QTextEdit {
                background-color: #1E1E1E;
                color: #33FF33;
                font-family: "Cascadia Code", "JetBrains Mono", "Microsoft YaHei", monospace;
                font-size: 11px;
                line-height: 1.0;  /* 减小行高 */
                border: 1px solid #333333;
                border-radius: 4px;
                padding: 4px;  /* 减小内边距 */
            }
            QTextEdit:focus {
                border: 1px solid #444444;
            }
            /* 自定义滚动条样式 */
            QScrollBar:vertical {
                background: #1E1E1E;
                width: 10px;
                border: none;
            }
            QScrollBar::handle:vertical {
                background: #404040;
                min-height: 20px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical:hover {
                background: #505050;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: none;
            }
        """)
        layout.addWidget(self.output_text)
        self.output_text.verticalScrollBar().valueChanged.connect(
            self._handle_output_scroll_changed
        )
        
        # 修改其他标签和按钮的字体样式
        self.setStyleSheet("""
            QLabel {
                font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI";
                color: #333333;
            }
            QPushButton {
                font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI";
            }
            QComboBox {
                font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI";
            }
            QCheckBox {
                font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI";
            }
        """)
        
    def _save_quality_setting(self, index):
        """保存画质选择到配置"""
        self.config.set_quality_index(index)

    def _sync_quality_setting(self, index):
        """接收普通下载窗口的通用画质变更。"""
        if not 0 <= index <= 5 or self.quality_combo.currentIndex() == index:
            return
        blocker = QSignalBlocker(self.quality_combo)
        self.quality_combo.setCurrentIndex(index)
        del blocker

    def _save_resilient_retry_setting(self, state):
        """保存播放列表模式的稳健重试开关"""
        self.config.config['playlist_resilient_retry'] = (state == Qt.CheckState.Checked.value)
        self.config.save_config()

    def browse_location(self):
        """浏览并选择下载位置"""
        current_path = self.location_input.text()
        # 确保使用当前路径作为起始路径（如果存在）
        start_path = current_path if os.path.exists(current_path) else os.path.expanduser("~")
        
        folder = QFileDialog.getExistingDirectory(
            self, "选择下载文件夹", start_path
        )
        
        if folder:
            # 使用os.path.normpath规范化路径，确保使用正确的路径分隔符
            folder = os.path.normpath(folder)
            self.location_input.setText(folder)
            # 保存到配置
            self.config.config['download_path'] = folder
            self.config.save_config()

    def _reset_download_tracking(self):
        """重置当前下载任务的状态追踪"""
        self.item_states = {}
        self.current_item_id = None
        self.current_merging_id = None
        self.total_items_expected = 0
        self.stdout_buffer = ""
        self.stderr_buffer = ""
        self._item_recovery_count = 0
        self._media_round = 1
        self._media_attempt = 1
        self._subtitle_recovery_count = 0
        self._process_subtitle_only = False
        self._process_is_subtitle_retry = False

    def _ensure_item_state(self, video_id, title=None):
        """确保视频条目状态存在并返回状态字典"""
        if not video_id:
            return None

        state = self.item_states.get(video_id)
        if not state:
            state = {
                "id": video_id,
                "title": video_id,
                "status": "unknown",
                "stage": "",
                "reason_code": "",
                "reason_text": "",
                "video_status": "unknown",
                "video_reason_code": "",
                "video_reason_text": "",
                "subtitle_status": "not_requested",
                "subtitle_reason_code": "",
                "subtitle_reason_text": "",
                "pending_retry_exhausted": False,
                "seen_merger": False,
                "final_merged": False,
                "order": len(self.item_states) + 1
            }
            self.item_states[video_id] = state

        if title and (not state["title"] or state["title"] == video_id):
            state["title"] = title
        return state

    def _extract_video_id(self, text):
        """从日志文本中提取视频ID"""
        if not text:
            return None

        # YouTube ID 通常为 11 位，这里放宽为 10-20 位以兼容少量变体并避免误匹配 [download] 等标签
        bracket_match = re.search(r'\[([A-Za-z0-9_-]{10,20})\](?:\.[A-Za-z0-9_-]+)?', text)
        if bracket_match:
            return bracket_match.group(1)

        watch_match = re.search(r'[?&]v=([A-Za-z0-9_-]{10,20})', text)
        if watch_match:
            return watch_match.group(1)

        return None

    def _extract_display_title(self, path_text):
        """从文件路径中提取可读标题"""
        if not path_text:
            return None
        filename = os.path.basename(path_text.strip())
        if not filename:
            return None
        title = os.path.splitext(filename)[0]
        # 去掉中间格式后缀，例如 .f401 / .f140-1
        title = re.sub(r'\.f\d+(?:-\d+)?$', '', title)
        return title.strip() or None

    @staticmethod
    def _is_subtitle_path(path_text):
        """判断日志中的路径是否为字幕文件。"""
        cleaned = (path_text or "").split(" (pass -k", 1)[0].strip().strip('"')
        return bool(re.search(
            r"\.(?:srt|vtt|ass|lrc|sbv|sub|ttml)(?:\s|$)",
            cleaned.lower(),
        ))

    def _mark_item_failed(self, video_id, reason_code, reason_text, stage):
        """标记条目失败"""
        state = self._ensure_item_state(video_id)
        if not state or state["final_merged"]:
            return

        state["status"] = "failed"
        state["reason_code"] = reason_code
        state["reason_text"] = (reason_text or "").strip()[:300]
        state["stage"] = stage
        state["pending_retry_exhausted"] = False
        if stage == "subtitle":
            state["subtitle_status"] = "failed"
            state["subtitle_reason_code"] = reason_code
            state["subtitle_reason_text"] = (reason_text or "").strip()[:300]
        else:
            state["video_status"] = "failed"
            state["video_reason_code"] = reason_code
            state["video_reason_text"] = (reason_text or "").strip()[:300]

    def _mark_item_completed(self, video_id, merged=False):
        """标记条目成功完成"""
        state = self._ensure_item_state(video_id)
        if not state:
            return

        state["status"] = "ok"
        state["pending_retry_exhausted"] = False
        state["reason_code"] = ""
        state["reason_text"] = ""
        state["video_status"] = "ok"
        state["video_reason_code"] = ""
        state["video_reason_text"] = ""
        if merged:
            state["seen_merger"] = True
            state["final_merged"] = True
            state["stage"] = "merge"

    def _set_subtitle_status(self, video_id, status, reason_code="", reason_text=""):
        """单独记录字幕结果，避免字幕失败覆盖视频成功状态。"""
        state = self._ensure_item_state(video_id)
        if not state:
            return
        state["subtitle_status"] = status
        state["subtitle_reason_code"] = reason_code
        state["subtitle_reason_text"] = (reason_text or "").strip()[:300]

    def _mark_retry_exhausted_pending(self, video_id, reason_text):
        """标记达到重试上限，等待后续判断是否真正失败"""
        state = self._ensure_item_state(video_id)
        if not state or state["final_merged"]:
            return

        state["pending_retry_exhausted"] = True
        state["reason_code"] = "retries_exhausted"
        state["reason_text"] = (reason_text or "").strip()[:300]
        if not state["stage"]:
            state["stage"] = "download"

    def _finalize_pending_for_item(self, video_id, switched_to_next=False):
        """在切换条目或任务结束时，确认是否应将重试上限条目标记为失败"""
        if not video_id:
            return

        state = self.item_states.get(video_id)
        if not state:
            return

        if state["pending_retry_exhausted"] and state["status"] != "ok":
            reason = state["reason_text"] or "网络读取不完整，重试已达到上限（10/10）"
            if switched_to_next:
                reason = f"{reason}，并已切换到下一个条目"
            self._mark_item_failed(video_id, "retries_exhausted", reason, "download")
        state["pending_retry_exhausted"] = False

    def _parse_stream_text(self, text, is_error=False):
        """解析 stdout/stderr 流并进行条目状态追踪"""
        buffer_name = "stderr_buffer" if is_error else "stdout_buffer"
        combined = getattr(self, buffer_name) + text
        normalized = combined.replace('\r\n', '\n').replace('\r', '\n')
        parts = normalized.split('\n')

        if normalized.endswith('\n'):
            lines = parts[:-1]
            remainder = ""
        else:
            lines = parts[:-1]
            remainder = parts[-1] if parts else ""

        setattr(self, buffer_name, remainder)

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            self._track_line(line, is_error=is_error)

    def _flush_stream_buffers(self):
        """处理残留在缓冲区中的最后一行文本"""
        if self.stdout_buffer.strip():
            self._track_line(self.stdout_buffer.strip(), is_error=False)
        if self.stderr_buffer.strip():
            self._track_line(self.stderr_buffer.strip(), is_error=True)
        self.stdout_buffer = ""
        self.stderr_buffer = ""

    def _track_line(self, line, is_error=False):
        """按行跟踪下载/合并状态"""
        # 某些失败会发生在 Destination 之前，先尽量从 URL/INFO 行绑定当前条目ID
        extracting_match = re.search(
            r'\[youtube\]\s+Extracting URL:\s+https?://[^\s]+[?&]v=([A-Za-z0-9_-]{10,20})',
            line
        )
        if extracting_match:
            video_id = extracting_match.group(1)
            self.current_item_id = video_id
            state = self._ensure_item_state(video_id)
            if state and not state["stage"]:
                state["stage"] = "download"

        info_match = re.search(r'^\[info\]\s+([A-Za-z0-9_-]{10,20}):', line)
        if info_match:
            video_id = info_match.group(1)
            self.current_item_id = video_id
            state = self._ensure_item_state(video_id)
            if state and not state["stage"]:
                state["stage"] = "download"

        youtube_step_match = re.search(r'^\[youtube\]\s+([A-Za-z0-9_-]{10,20}):', line)
        if youtube_step_match:
            video_id = youtube_step_match.group(1)
            self.current_item_id = video_id
            state = self._ensure_item_state(video_id)
            if state and not state["stage"]:
                state["stage"] = "download"

        item_match = re.search(r'\[download\] Downloading item (\d+) of (\d+)', line)
        if item_match:
            _, total = item_match.groups()
            try:
                self.total_items_expected = max(self.total_items_expected, int(total))
            except ValueError:
                pass
            self._finalize_pending_for_item(self.current_item_id, switched_to_next=True)
            self.current_item_id = None
            self.current_merging_id = None
            return

        lower = line.lower()
        if "there are no subtitles for the requested languages" in lower:
            if self.current_item_id:
                self._set_subtitle_status(
                    self.current_item_id,
                    "unavailable",
                    "subtitle_unavailable",
                    "没有所选语言的作者字幕",
                )
            return

        if "downloading subtitles:" in lower or "writing video subtitles to:" in lower:
            if self.current_item_id:
                state = self._ensure_item_state(self.current_item_id)
                if state and state.get("subtitle_status") != "unavailable":
                    self._set_subtitle_status(self.current_item_id, "pending")

        if '[download] Destination: ' in line:
            path_text = line.split('[download] Destination: ', 1)[-1].strip()
            video_id = self._extract_video_id(path_text)
            title = self._extract_display_title(path_text)
            if video_id:
                self.current_item_id = video_id
                state = self._ensure_item_state(video_id, title)
                if state:
                    state["stage"] = "download"
            return

        if '[Merger] Merging formats into ' in line:
            merged_path = line.split('[Merger] Merging formats into ', 1)[-1].strip().strip('"')
            video_id = self._extract_video_id(merged_path) or self.current_item_id
            if video_id:
                self.current_merging_id = video_id
                state = self._ensure_item_state(video_id, self._extract_display_title(merged_path))
                if state:
                    state["seen_merger"] = True
                    state["stage"] = "merge"
            return

        if line.startswith('Deleting original file '):
            path_text = line.split('Deleting original file ', 1)[-1]
            video_id = self._extract_video_id(path_text)
            if video_id:
                if self._is_subtitle_path(path_text):
                    self._set_subtitle_status(video_id, "ok")
                else:
                    self._mark_item_completed(video_id, merged=True)
                    if self.current_merging_id == video_id:
                        self.current_merging_id = None
            return

        if 'has already been downloaded' in line and self._is_subtitle_path(line):
            video_id = self._extract_video_id(line) or self.current_item_id
            if video_id:
                self._set_subtitle_status(video_id, "ok")
            return

        if 'has already been downloaded and merged' in line:
            video_id = self._extract_video_id(line) or self.current_item_id
            if video_id:
                self._mark_item_completed(video_id, merged=True)
            return

        if 'Retrying (10/10)' in line:
            video_id = self.current_item_id
            if video_id:
                self._mark_retry_exhausted_pending(video_id, line)
            return

        if 'Giving up after 10 retries' in line:
            video_id = self.current_item_id
            if video_id:
                self._mark_item_failed(video_id, "retries_exhausted", line, "download")
            return

        # yt-dlp 会把大量正常的 verbose/debug 信息写入 stderr，例如字幕转换时的
        # ``[debug] ffmpeg command line``。stderr 只代表输出通道，不能直接视为失败；
        # 这里只处理日志内容本身明确表明失败的行。
        explicit_error = (
            'error:' in lower
            or lower.startswith('error ')
            or 'conversion failed' in lower
        )
        if explicit_error:
            target_id = self.current_merging_id or self.current_item_id
            if not target_id:
                return

            if any(key in lower for key in ['ffmpeg', 'merger', 'postprocess', 'conversion failed']):
                self._mark_item_failed(target_id, "merge_failed", line, "merge")
            elif any(key in lower for key in ['unable to download', 'video unavailable']):
                self._mark_item_failed(target_id, "download_failed", line, "download")
            elif 'error:' in lower:
                self._mark_item_failed(target_id, "download_failed", line, "download")

    def _format_failure_reason(self, state, result_type=None):
        """将失败状态格式化为用户可读原因"""
        if result_type == "video":
            code = state.get("video_reason_code")
            raw_text = state.get("video_reason_text", "")
        elif result_type == "subtitle":
            code = state.get("subtitle_reason_code")
            raw_text = state.get("subtitle_reason_text", "")
        else:
            code = state.get("reason_code")
            raw_text = state.get("reason_text", "")
        if code == "subtitle_download":
            total_attempts = (
                SUBTITLE_ONLY_MAX_ATTEMPTS
                if self._active_download_start
                and self._active_download_start.get("subtitle_only_mode")
                else recovery_total_attempts(code)
            )
            return f"{failure_title(code)}（{total_attempts}次尝试均失败）"
        if code == "subtitle_probe_failed":
            return f"字幕清单读取失败：{raw_text or '无法读取可用字幕'}"
        if code in {
            "login_required",
            "cookies_unavailable",
            "media_403",
            "sabr_stalled",
            "dns_resolution",
            "pot_startup",
            "pot_generation",
            "format_unavailable",
            "video_unavailable",
        }:
            return failure_title(code)
        if code == "retries_exhausted":
            return "下载失败：网络读取不完整，重试达到上限（10/10）"
        if code == "merge_failed":
            return f"合并失败：{raw_text or 'ffmpeg 后处理阶段报错'}"
        if code == "download_failed":
            return f"下载失败：{raw_text or '下载阶段出现错误'}"
        return f"失败：{raw_text or '未知错误'}"

    def _append_download_summary(self):
        """分别汇总视频与字幕结果。"""
        sorted_states = sorted(self.item_states.values(), key=lambda x: x["order"])
        observed_total = len(self.item_states)
        total_count = self.total_items_expected if self.total_items_expected > 0 else observed_total
        video_ok = [state for state in sorted_states if state.get("video_status") == "ok"]
        video_failed = [state for state in sorted_states if state.get("video_status") == "failed"]
        video_unknown_count = max(total_count - len(video_ok) - len(video_failed), 0)

        subtitle_only_mode = bool(
            self._active_download_start
            and self._active_download_start.get("subtitle_only_mode")
        )
        summary_lines = [
            "",
            "========== 下载结果摘要 ==========",
            f"总视频：{total_count}",
        ]
        if subtitle_only_mode:
            summary_lines.append("视频：未下载（仅下载字幕模式）")
        else:
            summary_lines.append(f"视频：成功 {len(video_ok)}，失败 {len(video_failed)}")
            if video_unknown_count > 0:
                summary_lines.append(f"视频未判定：{video_unknown_count}")

        subtitle_enabled = bool(
            self._active_download_start
            and self._active_download_start.get("write_subtitles")
        )
        subtitle_failed = []
        if subtitle_enabled:
            subtitle_ok = [
                state for state in sorted_states if state.get("subtitle_status") == "ok"
            ]
            subtitle_unavailable = [
                state for state in sorted_states
                if state.get("subtitle_status") == "unavailable"
            ]
            subtitle_failed = [
                state for state in sorted_states if state.get("subtitle_status") == "failed"
            ]
            subtitle_known_count = (
                len(subtitle_ok) + len(subtitle_unavailable) + len(subtitle_failed)
            )
            subtitle_unknown_count = max(total_count - subtitle_known_count, 0)
            summary_lines.append(
                f"字幕：成功 {len(subtitle_ok)}，失败 {len(subtitle_failed)}"
            )
            if subtitle_unavailable:
                summary_lines.append(
                    f"未匹配到字幕：{len(subtitle_unavailable)}"
                )
            if subtitle_unknown_count > 0:
                summary_lines.append(f"字幕未判定：{subtitle_unknown_count}")

        if video_failed:
            summary_lines.append("视频失败条目：")
            for state in video_failed:
                title = state.get("title") or state["id"]
                reason = self._format_failure_reason(state, "video")
                summary_lines.append(f"- [{state['id']}] {title}：{reason}")

        if subtitle_failed:
            summary_lines.append("字幕失败条目：")
            for state in subtitle_failed:
                title = state.get("title") or state["id"]
                reason = self._format_failure_reason(state, "subtitle")
                summary_lines.append(f"- [{state['id']}] {title}：{reason}")

        if subtitle_enabled:
            subtitle_unavailable = [
                state for state in sorted_states
                if state.get("subtitle_status") == "unavailable"
            ]
            if subtitle_unavailable:
                summary_lines.append("未匹配到字幕的条目：")
                for state in subtitle_unavailable:
                    title = state.get("title") or state["id"]
                    summary_lines.append(
                        f"- [{state['id']}] {title}：没有所选语言的作者字幕"
                    )

        if video_failed or subtitle_failed:
            summary_lines.append("处理建议：")
            advice_codes = []
            for state in video_failed:
                code = state.get("video_reason_code") or "download_failed"
                if code == "retries_exhausted":
                    code = "download_failed"
                if code not in advice_codes:
                    advice_codes.append(code)
            for state in subtitle_failed:
                code = state.get("subtitle_reason_code") or "subtitle_download"
                if code == "subtitle_probe_failed":
                    code = "subtitle_download"
                if code not in advice_codes:
                    advice_codes.append(code)
            for code in advice_codes:
                summary_lines.append(f"- {failure_advice(code)}")
            if subtitle_failed:
                summary_lines.append(
                    "可重新执行同一播放列表；已有同名视频不会被覆盖，"
                    "程序会再次尝试补齐字幕。"
                )
            elif video_failed:
                summary_lines.append(
                    "修复后可重新执行同一播放列表，并勾选“跳过曾经下载过的视频”，"
                    "程序会跳过已完成条目。"
                )
        else:
            summary_lines.append("本次下载未发现失败条目。")

        summary_lines.append("==================================")
        self._append_output_log("\n".join(summary_lines))
    
    def start_download(self):
        """开始下载播放列表"""
        if self.download_button.text() == "取消下载":
            self.cancel_download()
            return

        url = self.url_combo.currentText().strip()
        # 如果是完整格式(标题 - URL)，提取URL部分
        if " - http" in url:
            url = url.split(" - ")[-1]
        
        if not url:
            QMessageBox.warning(self, "错误", "请输入播放列表或频道URL")
            return
            
        try:
            self._reset_download_tracking()
            self._playlist_metadata = None
            self._playlist_item_index = 0
            self._saw_download_progress = False
            self._cancel_requested = False
            self._last_process_output = ""
            self._last_process_error = ""

            # 获取下载路径并规范化
            output_path = os.path.normpath(self.location_input.text())
            if not output_path:
                QMessageBox.warning(self, "错误", "请选择下载位置")
                return
            
            # 确保下载目录存在
            os.makedirs(output_path, exist_ok=True)
            
            # 设置下载记录文件路径 (在项目根目录)
            root_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
            archive_file = os.path.normpath(os.path.join(root_dir, "downloaded_videos_list.txt"))
            
            # 创建进程
            self.process = QProcess()
            
            # 设置环境变量，强制使用 UTF-8
            env = QProcess.systemEnvironment()
            env.append("PYTHONIOENCODING=utf-8")
            env.append("PYTHONUTF8=1")
            env.append("LANG=zh_CN.UTF-8")  # 添加语言环境设置
            
            # 创建 QProcessEnvironment
            process_env = QProcessEnvironment()
            for env_str in env:
                if '=' in env_str:
                    key, value = env_str.split('=', 1)
                    process_env.insert(key, value)
            bin_dir = os.path.normpath(os.path.join(root_dir, "bin"))
            process_env.insert("PATH", bin_dir + os.pathsep + process_env.value("PATH", ""))
            self.process.setProcessEnvironment(process_env)
            
            self.process.readyReadStandardOutput.connect(self.handle_output)
            self.process.readyReadStandardError.connect(self.handle_error)
            self.process.finished.connect(self.download_finished)
            
            # 构建逐条下载所需的公共参数
            program = os.path.normpath(os.path.join(root_dir, "bin", "yt-dlp.exe"))
            # 根据画质选择设置下载参数
            quality_index = self.quality_combo.currentIndex()
            format_option = ('bv*+ba' if quality_index == 0 else 
                            'bv[ext=mp4]+ba[ext=m4a]' if quality_index == 1 else 
                            'bv[ext=mp4][height<=2160]+ba[ext=m4a]' if quality_index == 2 else
                            'bv[ext=mp4][height<=1080]+ba[ext=m4a]' if quality_index == 3 else
                            'bv[ext=mp4][height<=480]+ba[ext=m4a]' if quality_index == 4 else
                            'ba/b')  # 选择最佳音频
            
            common_args = [
                "--no-restrict-filenames",  # 允许文件名包含特殊字符
                "--encoding", "utf-8",      # 强制使用 UTF-8 编码
                "-f", format_option,        # 使用选择的画质/格式
                "--ffmpeg-location", os.path.normpath(os.path.join(root_dir, "bin", "ffmpeg.exe")),
                "--no-overwrites",
            ]
            
            # “全部字幕”可直接交给 yt-dlp；按语言优选则在每个条目解析后精确添加。
            subtitle_groups = ()
            subtitle_all_languages = False
            if self.subtitle_checkbox.isChecked():
                subtitle_groups = self.subtitle_checkbox.selected_groups()
                subtitle_all_languages = self.subtitle_checkbox.all_languages_selected()
                if not subtitle_all_languages and not subtitle_groups:
                    QMessageBox.warning(self, "字幕设置", "请至少选择一种字幕语言。")
                    return
            subtitle_only_mode = bool(
                self.subtitle_checkbox.isChecked()
                and self.subtitle_checkbox.subtitle_only_selected()
            )
            
            # 根据复选框状态决定是否使用断点续传
            if self.archive_checkbox.isChecked() and not subtitle_only_mode:
                common_args.extend(["--download-archive", archive_file])

            # 稳健重试参数：平衡成功率与等待体验
            if self.resilient_retry_checkbox.isChecked():
                common_args.extend([
                    "--retries", "10",
                    "--fragment-retries", "10",
                    "--retry-sleep", "http:exp=1:8",
                    "--retry-sleep", "fragment:exp=1:8",
                    "--socket-timeout", "15"
                ])
            
            # 如果选择了 MP3 格式，添加音频提取和转换参数
            if quality_index == 5:  # MP3 选项
                common_args.extend([
                    "-x",                      # 提取音频
                    "--audio-format", "mp3",   # 指定输出格式为 mp3
                    "--audio-quality", "320",  # 设置比特率 320kbps
                    "--postprocessor-args", "-codec:a libmp3lame"  # 使用 LAME 编码器
                ])
            
            pot_server_home = os.path.normpath(os.path.join(
                root_dir, "bin", "bgutil-ytdlp-pot-provider", "server"
            ))

            logging.debug(f"播放列表解析程序: {program}")
            logging.debug(f"逐条下载公共参数: {common_args}")
            logging.debug(f"下载目录: {output_path}")
            logging.debug(f"下载记录文件: {archive_file}")

            bin_dir_path = Path(root_dir) / "bin"
            self._pending_download_start = {
                "program": program,
                "common_args": common_args,
                "output_path": output_path,
                "url": url,
                "pot_server_home": pot_server_home,
                "write_subtitles": self.subtitle_checkbox.isChecked(),
                "subtitle_groups": subtitle_groups,
                "subtitle_all_languages": subtitle_all_languages,
                "subtitle_only_mode": subtitle_only_mode,
                "subtitle_tags_by_video_id": {},
            }

            if (
                playlist_client_requires_pot()
                and ("youtube.com" in url.lower() or "youtu.be" in url.lower())
            ):
                self._start_youtube_prewarm(bin_dir_path)
                return

            self._start_pending_download_process()
            
        except Exception as e:
            logging.error(f"下载出错: {str(e)}", exc_info=True)
            self.status_label.setText(f"下载出错: {str(e)}")
            QMessageBox.critical(self, "错误", f"下载失败：{str(e)}")

    def cancel_download(self):
        """取消当前播放列表下载或预热。"""
        self._cancel_requested = True

        if self._subtitle_probe_in_progress:
            self._subtitle_probe_in_progress = False
            probe_process = self._subtitle_probe_process
            if probe_process and probe_process.poll() is None:
                probe_process.terminate()
            self._subtitle_probe_process = None
            self._pending_download_start = None
            self._active_download_start = None
            self.status_label.setText("已取消")
            self._set_download_button_idle()
            self.back_button.setEnabled(True)
            return

        if self._playlist_extraction_in_progress:
            self._playlist_extraction_in_progress = False
            extract_process = self._playlist_extract_process
            if extract_process and extract_process.poll() is None:
                extract_process.terminate()
            self._pending_download_start = None
            self._active_download_start = None
            self.status_label.setText("已取消")
            self._set_download_button_idle()
            self.back_button.setEnabled(True)
            return

        if self._prewarm_in_progress:
            self._prewarm_in_progress = False
            self._pending_download_start = None
            self._active_download_start = None
            self._set_header_status("")
            self.status_label.setText("已取消")
            self._set_download_button_idle()
            self.back_button.setEnabled(True)
            return

        if self.process and self.process.state() == QProcess.ProcessState.Running:
            self.process.kill()
    
    def handle_output(self):
        """处理输出"""
        try:
            data = self.process.readAllStandardOutput().data()
            try:
                text = data.decode('utf-8')
            except UnicodeDecodeError:
                text = data.decode('utf-8', errors='replace')
            
            # 记录调试信息
            logging.debug(f"Raw output: {text}")
            self._last_process_output += text
            self._parse_stream_text(text, is_error=False)
            
            # 处理输出文本
            self._append_output_log(text)
            
            # 更新进度信息
            if '[download]' in text:
                # 检查是否包含文件名信息 - 使用更严格的匹配
                if '[download] Destination: ' in text:
                    # 只处理真正的目标文件名行
                    lines = text.split('\n')
                    for line in lines:
                        if '[download] Destination: ' in line:
                            # 确保这是一个视频文件
                            filename = line.split('[download] Destination: ')[-1].strip()
                            if any(filename.endswith(ext) for ext in ['.mp4', '.webm', '.mkv']):
                                self.filename_label.setText(f"正在下载: {filename}")
                                break
                # 处理播放列表进度信息
                elif 'Downloading item' in text:
                    match = re.search(r'\[download\] Downloading item (\d+) of (\d+)', text)
                    if match:
                        current, total = match.groups()
                        self.total_progress_label.setText(f"正在下载第 {current} 个视频，共 {total} 个")
                # 处理单个视频的下载进度
                elif '%' in text and 'of' in text:
                    try:
                        self._saw_download_progress = True
                        # 兼容普通格式和 SABR 格式（带流编号前缀如 "2:"）
                        progress_match = re.search(
                            r'\[download\]\s+([\d.]+)%\s+of\s+~?\s*([\d.]+\S+)\s+at\s+([\d.]+\S+)\s+ETA\s+(\S+)',
                            text
                        )
                        if progress_match:
                            percent = progress_match.group(1) + '%'
                            size = progress_match.group(2)
                            speed = progress_match.group(3)
                            progress_text = f"单个视频下载进度: {percent}  大小: {size}  速度: {speed}"
                            self.status_label.setText(progress_text)
                    except (IndexError, ValueError) as e:
                        logging.error(f"解析进度信息出错: {str(e)}")
                    
        except Exception as e:
            logging.error(f"处理输出时出错: {str(e)}", exc_info=True)
    
    def handle_error(self):
        """处理错误输出"""
        try:
            data = self.process.readAllStandardError().data().decode('utf-8', errors='ignore')
            # 错误信息记录到日志
            logging.error(f"下载错误: {data}")
            self._last_process_error += data
            self._parse_stream_text(data, is_error=True)
            
            # 对用户显示更友好的错误信息
            if "Unable to download" in data:
                self._append_output_log("⚠️ 当前客户端无法下载，正在准备备用方案")
            elif "Video unavailable" in data:
                self._append_output_log("⚠️ 当前客户端未取得可用视频，正在准备备用方案")
            # 其他错误信息不显示给用户
            
        except Exception as e:
            # 错误只记录到日志，不显示给用户
            logging.error(f"处理错误输出时出错: {str(e)}", exc_info=True)
    
    def download_finished(self, exit_code, exit_status):
        """处理当前播放列表条目的完成、恢复或失败。"""
        logging.info(f"下载进程结束 - 退出码: {exit_code}, 状态: {exit_status}")
        self._flush_stream_buffers()

        if self._cancel_requested:
            self._finish_playlist_download(cancelled=True)
            return

        metadata = self._playlist_metadata
        if metadata is None or self._playlist_item_index >= len(metadata.items):
            self._finish_playlist_download()
            return

        item = metadata.items[self._playlist_item_index]
        if exit_code == 0:
            state = self._ensure_item_state(item.video_id, item.title)
            task_subtitle_only = bool(
                self._active_download_start.get("subtitle_only_mode")
            )
            if not task_subtitle_only:
                self._mark_item_completed(
                    item.video_id,
                    merged=bool(state and state.get("seen_merger")),
                )
            if (
                self._process_subtitle_only
                and state
                and state.get("subtitle_status") == "pending"
            ):
                self._set_subtitle_status(item.video_id, "ok")
            elif (
                self._active_download_start.get("write_subtitles")
                and state
                and state.get("subtitle_status") == "pending"
            ):
                self._set_subtitle_status(item.video_id, "ok")
            if task_subtitle_only:
                self._append_output_log(f"✅ 字幕下载完成（客户端：{PLAYLIST_CLIENT}）")
            elif self._process_subtitle_only:
                self._append_output_log(f"✅ 字幕补救完成（客户端：{PLAYLIST_CLIENT}）")
            else:
                self._append_output_log(f"✅ 下载完成（客户端：{PLAYLIST_CLIENT}）")
            self._advance_playlist_item()
            return

        failure_code = classify_youtube_failure(
            self._last_process_output,
            self._last_process_error,
        )
        task_subtitle_only = bool(
            self._active_download_start.get("subtitle_only_mode")
        )
        media_recovery = (
            failure_code in MEDIA_RECOVERY_FAILURES
            and not task_subtitle_only
            and not self._process_is_subtitle_retry
        )
        next_media = None
        if task_subtitle_only:
            retry_count = self._subtitle_recovery_count
            can_recover = should_retry_subtitle_only_failure(
                failure_code,
                retry_count,
            )
        elif self._process_is_subtitle_retry:
            can_recover = should_retry_subtitle_only_failure(
                failure_code, self._subtitle_recovery_count,
            )
        elif media_recovery:
            next_media = next_media_attempt(self._media_round, self._media_attempt)
            can_recover = next_media is not None
        else:
            if failure_code == "subtitle_download":
                retry_count = self._subtitle_recovery_count
                can_recover = should_retry_youtube_failure(
                    failure_code,
                    retry_count,
                    self._saw_download_progress,
                )
            else:
                retry_count = self._item_recovery_count
                can_recover = should_retry_youtube_failure(
                    failure_code,
                    retry_count,
                    self._saw_download_progress,
                )

        if can_recover:
            refresh_media_token = False
            subtitle_recovery = (
                task_subtitle_only or self._process_is_subtitle_retry
                or failure_code == "subtitle_download"
            )
            if task_subtitle_only:
                self._subtitle_recovery_count += 1
                next_attempt = self._subtitle_recovery_count + 1
                state = self._ensure_item_state(item.video_id, item.title)
                if state:
                    state["video_status"] = "not_requested"
                    state["video_reason_code"] = ""
                    state["video_reason_text"] = ""
                self._set_subtitle_status(item.video_id, "pending")
            elif failure_code == "subtitle_download" or self._process_is_subtitle_retry:
                self._subtitle_recovery_count += 1
                next_attempt = self._subtitle_recovery_count + 1
                state = self._ensure_item_state(item.video_id, item.title)
                if state:
                    state["video_status"] = (
                        "not_requested"
                        if self._active_download_start.get("subtitle_only_mode")
                        else "ok"
                    )
                    state["video_reason_code"] = ""
                    state["video_reason_text"] = ""
                self._set_subtitle_status(item.video_id, "pending")
            elif media_recovery:
                refresh_media_token = next_media[0] != self._media_round
                self._media_round, self._media_attempt = next_media
            else:
                self._item_recovery_count += 1
                next_attempt = self._item_recovery_count + 1
            total_attempts = (
                SUBTITLE_ONLY_MAX_ATTEMPTS
                if task_subtitle_only and failure_code == "subtitle_download"
                else recovery_total_attempts(failure_code)
            )
            message = RECOVERY_MESSAGES.get(
                failure_code,
                "YouTube 下载失败，正在重新解析",
            )
            if media_recovery:
                context = self._media_attempt_context()
                action = (
                    "将刷新当前视频 Token 并续传"
                    if refresh_media_token else "重新解析地址并续传"
                )
                cause = {
                    "media_403": "HTTP 403",
                    "sabr_stalled": "流传输停滞",
                    "sabr_token_invalid": "SABR Token 无效",
                }[failure_code]
                message = f"{context}：{cause}，{action}"
                self.status_label.setText(message)
                self._append_output_log(f"⚠️ {message}")
            else:
                self.status_label.setText(
                    f"{message}（{next_attempt}/{total_attempts}）"
                )
                self._append_output_log(
                    f"⚠️ {message}"
                    f"{'并断点续传' if not subtitle_recovery else ''}"
                    f"（第 {next_attempt}/{total_attempts} 次尝试）..."
                )
            state = self._ensure_item_state(item.video_id, item.title)
            if state:
                state["status"] = "unknown"
                state["reason_code"] = ""
                state["reason_text"] = ""
                state["pending_retry_exhausted"] = False
                if not subtitle_recovery:
                    state["video_status"] = "unknown"
                    state["video_reason_code"] = ""
                    state["video_reason_text"] = ""
            QTimer.singleShot(
                SUBTITLE_RETRY_DELAY_MS
                if subtitle_recovery
                else 0,
                lambda subtitle_only=subtitle_recovery, refresh_media_token=refresh_media_token,
                active=self._active_download_start, item_index=self._playlist_item_index:
                    self._restart_playlist_item(
                        active,
                        item_index,
                        refresh_pot_cache=subtitle_only or refresh_media_token,
                        subtitle_only=subtitle_only,
                    ),
            )
            return

        state = self._ensure_item_state(item.video_id, item.title)
        if (
            self._process_subtitle_only
            or not state
            or state.get("reason_code") != "merge_failed"
        ):
            final_code = failure_code or "download_failed"
            failure_detail = extract_failure_detail(
                self._last_process_output,
                self._last_process_error,
            )
            if task_subtitle_only and state:
                state["video_status"] = "not_requested"
                state["video_reason_code"] = ""
                state["video_reason_text"] = ""
            self._mark_item_failed(
                item.video_id,
                final_code,
                failure_detail,
                "subtitle"
                if self._process_subtitle_only or final_code == "subtitle_download"
                else "download",
            )
        final_reason = self._format_failure_reason(
            self._ensure_item_state(item.video_id, item.title)
        )
        if media_recovery:
            final_reason = f"{self._media_attempt_context()}失败：{final_reason}"
        self._append_output_log(
            f"❌ {final_reason}"
        )
        logging.error(f"播放列表条目下载失败: {item.video_id}, 退出码: {exit_code}")

        if failure_code in {"login_required", "cookies_unavailable"}:
            self._append_output_log(f"建议：{failure_advice(failure_code)}")
            self._append_output_log("该问题可能影响整个播放列表，任务已停止。")
            self._finish_playlist_download()
            return

        self._append_output_log("已记录错误并继续下一个视频。")
        self._advance_playlist_item()
    
    def back_to_main(self):
        """返回主窗口"""
        if self._playlist_extraction_in_progress:
            self.cancel_download()
            self.parent_window.show()
            self.hide()
            return

        if self._prewarm_in_progress:
            self._prewarm_in_progress = False
            self._pending_download_start = None
            self._active_download_start = None
            self._cancel_requested = True
            self._set_download_button_idle()
            self.parent_window.show()
            self.hide()
            return

        if self.process and self.process.state() == QProcess.ProcessState.Running:
            reply = QMessageBox.question(
                self,
                "确认返回",
                "下载正在进行中，确定要返回吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.No:
                return
            self._cancel_requested = True
            self.process.kill()
        
        # 直接显示主窗口并关闭当前窗口，不触发closeEvent
        self.parent_window.show()
        self.hide()  # 改用hide而不是close
    
    def closeEvent(self, event):
        """关闭窗口事件"""
        if self._playlist_extraction_in_progress:
            self.cancel_download()
            if self.parent_window:
                self.parent_window.show()
            event.accept()
            return

        if self._prewarm_in_progress:
            self._prewarm_in_progress = False
            self._pending_download_start = None
            self._active_download_start = None
            self._cancel_requested = True
            self._set_download_button_idle()
            if self.parent_window:
                self.parent_window.show()
            event.accept()
            return

        if self.process and self.process.state() == QProcess.ProcessState.Running:
            reply = QMessageBox.question(
                self,
                "确认关闭",
                "下载正在进行中，确定要关闭吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.No:
                event.ignore()
                return
            
            self._cancel_requested = True
            self.process.kill()
        
        # 如果用户确认关闭或没有正在进行的下载，则关闭窗口
        if self.parent_window:
            self.parent_window.show()
        event.accept()

    def _set_header_status(self, text, is_error=False):
        """更新顶部状态提示。"""
        color = "#D32F2F" if is_error else "#0288D1"
        self.header_status_label.setStyleSheet(
            f"""
            QLabel {{
                color: {color};
                font-size: 9pt;
                font-weight: 500;
                padding: 0 2px;
                background: transparent;
            }}
            """
        )
        self.header_status_label.setText(text)
        if text:
            self.header_status_label.adjustSize()
            self._position_header_status_label()
            self.header_status_label.show()
            self.header_status_label.raise_()
        else:
            self.header_status_label.hide()

    def _position_header_status_label(self):
        """将顶部状态提示固定在窗口右上角，不占用布局空间。"""
        right_margin = 12
        top_margin = 10
        x = max(
            right_margin,
            self.centralWidget().width() - self.header_status_label.width() - right_margin,
        )
        self.header_status_label.move(x, top_margin)

    def resizeEvent(self, event):
        """窗口尺寸变化时保持顶部提示位置稳定。"""
        super().resizeEvent(event)
        if self.header_status_label.isVisible():
            self._position_header_status_label()

    def _start_youtube_prewarm(self, bin_dir):
        """异步预热 YouTube 组件，避免界面卡死。"""
        if self._prewarm_in_progress:
            return

        self._prewarm_in_progress = True
        self._set_download_button_cancel_mode()
        self.back_button.setEnabled(False)
        self._append_output_log("正在初始化 YouTube 下载组件...")

        threading.Thread(
            target=self._run_youtube_prewarm,
            args=(Path(bin_dir),),
            daemon=True,
        ).start()

    def _run_youtube_prewarm(self, bin_dir):
        """后台执行预热。"""
        ok, message = prewarm_youtube_pot(bin_dir)
        self.youtube_prewarm_finished.emit(ok, message)

    def _handle_youtube_prewarm_finished(self, success, message):
        """处理预热完成后的界面与启动逻辑。"""
        was_waiting = self._prewarm_in_progress
        self._prewarm_in_progress = False

        if not was_waiting or self._pending_download_start is None:
            self._set_download_button_idle()
            self.back_button.setEnabled(True)
            return

        if not success:
            self._set_download_button_idle()
            self.back_button.setEnabled(True)
            self.status_label.setText("PO Token 组件启动失败")
            self._append_output_log(f"PO Token 组件启动失败：{message}")
            pending = self._pending_download_start
            self._pending_download_start = None
            logging.error(f"PO Token 组件启动失败: {message}")
            QMessageBox.critical(self, "PO Token 组件启动失败", message)
            if pending and pending.get("output_path"):
                self.config.config['download_path'] = pending["output_path"]
                self.config.save_config()
            return

        self._start_pending_download_process()

    def _start_pending_download_process(self):
        """后台解析播放列表，之后再逐条下载。"""
        pending = self._pending_download_start
        if not pending or self._playlist_extraction_in_progress:
            return

        self._playlist_extraction_in_progress = True
        self._set_download_button_cancel_mode()
        self.back_button.setEnabled(False)
        self.status_label.setText("正在读取播放列表...")
        self._append_output_log("正在读取播放列表条目...")

        threading.Thread(
            target=self._run_playlist_extraction,
            args=(pending,),
            daemon=True,
        ).start()

    def _run_playlist_extraction(self, pending):
        """后台调用 yt-dlp 获取扁平播放列表信息。"""
        command = [
            pending["program"],
            "--flat-playlist",
            "--dump-single-json",
            "--encoding", "utf-8",
        ]
        if playlist_client_requires_cookies():
            command.extend(["--cookies-from-browser", "firefox"])
        command.append(pending["url"])
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

        try:
            total_attempts = MAX_YOUTUBE_RECOVERY_RETRIES + 1
            for retry_count in range(total_attempts):
                if self._cancel_requested:
                    return

                extract_process = subprocess.Popen(
                    command,
                    cwd=pending["output_path"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
                self._playlist_extract_process = extract_process
                stdout, stderr = extract_process.communicate(timeout=120)
                if extract_process.returncode == 0:
                    metadata = parse_playlist_metadata(stdout)
                    if not metadata.items:
                        self.playlist_extraction_finished.emit(
                            False,
                            None,
                            "播放列表中没有可下载的视频",
                        )
                        return
                    self.playlist_extraction_finished.emit(True, metadata, "")
                    return

                failure_code = classify_youtube_failure(stdout, stderr)
                if should_retry_youtube_failure(failure_code, retry_count):
                    message = RECOVERY_MESSAGES.get(
                        failure_code,
                        "读取播放列表失败，正在自动重试",
                    )
                    self.playlist_extraction_retry.emit(
                        f"{message}（第 {retry_count + 2}/{total_attempts} 次尝试）..."
                    )
                    continue

                if failure_code:
                    message = f"{failure_title(failure_code)}。{failure_advice(failure_code)}"
                else:
                    lines = (stderr or stdout).strip().splitlines()
                    message = lines[-1] if lines else "未知错误"
                self.playlist_extraction_finished.emit(False, None, message)
                return
        except subprocess.TimeoutExpired:
            if self._playlist_extract_process:
                self._playlist_extract_process.kill()
            self.playlist_extraction_finished.emit(False, None, "读取播放列表超时（超过120秒）")
        except Exception as exc:
            self.playlist_extraction_finished.emit(False, None, str(exc))
        finally:
            self._playlist_extract_process = None

    def _handle_playlist_extraction_retry(self, message):
        """在界面中显示播放列表读取阶段的自动恢复状态。"""
        if not self._playlist_extraction_in_progress or self._cancel_requested:
            return
        self.status_label.setText(message.rstrip("."))
        self._append_output_log(f"⚠️ {message}")

    def _handle_playlist_extraction_finished(self, success, metadata, message):
        """接收播放列表信息并启动首个条目。"""
        was_waiting = self._playlist_extraction_in_progress
        self._playlist_extraction_in_progress = False
        if not was_waiting or self._cancel_requested:
            return

        if not success or metadata is None:
            self._pending_download_start = None
            self._set_download_button_idle()
            self.back_button.setEnabled(True)
            self.status_label.setText("读取播放列表失败")
            self._append_output_log(f"读取播放列表失败：{message}")
            QMessageBox.critical(self, "错误", f"读取播放列表失败：{message}")
            return

        pending = self._pending_download_start
        if not pending:
            return

        folder_name = safe_playlist_folder_name(metadata.title, metadata.playlist_id)
        pending["output_template"] = os.path.normpath(os.path.join(
            pending["output_path"],
            folder_name,
            "%(title)s [%(id)s].%(ext)s",
        ))
        self._active_download_start = pending
        self._pending_download_start = None
        self._playlist_metadata = metadata
        self._playlist_item_index = 0
        self.total_items_expected = len(metadata.items)
        for item in metadata.items:
            state = self._ensure_item_state(item.video_id, item.title)
            if pending.get("subtitle_only_mode"):
                state["video_status"] = "not_requested"

        self._append_output_log(
            f"已读取播放列表：{metadata.title}（共 {len(metadata.items)} 个视频）"
        )
        logging.info(f"开始逐条下载播放列表: {pending['url']}")

        self.config.config['download_path'] = pending["output_path"]
        self.config.save_config()
        self._start_active_download_process()

    def _media_attempt_context(self):
        return (f"第{self._media_round}/{MAX_MEDIA_TOKEN_ROUNDS}轮 "
                f"第{self._media_attempt}/{MAX_MEDIA_ATTEMPTS_PER_ROUND}次")

    def _restart_playlist_item(self, active, item_index, **kwargs):
        """延迟重试只作用于原任务，取消或切换条目后不再启动。"""
        if (self._cancel_requested
                or self._active_download_start is not active
                or self._playlist_item_index != item_index):
            return
        self._start_active_download_process(**kwargs)

    def _start_active_download_process(self, refresh_pot_cache=True, subtitle_only=False):
        """使用固定 mweb 客户端启动当前播放列表条目。"""
        active = self._active_download_start
        metadata = self._playlist_metadata
        if self._cancel_requested or not active or metadata is None:
            return

        if self._playlist_item_index >= len(metadata.items):
            self._finish_playlist_download()
            return

        item = metadata.items[self._playlist_item_index]
        effective_subtitle_only = bool(
            subtitle_only or active.get("subtitle_only_mode")
        )
        state = self._ensure_item_state(item.video_id, item.title)
        if (
            active.get("write_subtitles")
            and state
            and state.get("subtitle_status") == "not_requested"
        ):
            self._set_subtitle_status(item.video_id, "pending")
        if refresh_pot_cache and playlist_client_requires_pot():
            ok, message = invalidate_cached_youtube_pot(item.video_id)
            if not ok:
                self._mark_item_failed(
                    item.video_id,
                    "pot_cache_refresh_failed",
                    message,
                    "subtitle" if effective_subtitle_only else "initialization",
                )
                self._append_output_log(f"❌ {message}")
                logging.error(f"播放列表条目 Token 缓存刷新失败: {item.video_id}, {message}")
                if effective_subtitle_only:
                    self._advance_playlist_item()
                else:
                    self._finish_playlist_download()
                    QMessageBox.critical(self, "Token 缓存刷新失败", message)
                return

        if (
            active.get("write_subtitles")
            and not active.get("subtitle_all_languages")
            and active.get("subtitle_groups")
            and item.video_id not in active["subtitle_tags_by_video_id"]
        ):
            self._start_subtitle_probe(item)
            return

        if active.get("subtitle_all_languages"):
            subtitle_args = build_subtitle_download_args(all_languages=True)
        else:
            subtitle_args = build_subtitle_download_args(
                active["subtitle_tags_by_video_id"].get(item.video_id, ()),
            )

        args = build_playlist_item_args(
            item=item,
            common_args=active["common_args"],
            output_template=active["output_template"],
            pot_server_home=active["pot_server_home"],
            subtitle_args=subtitle_args,
        )
        if effective_subtitle_only:
            args = build_subtitle_only_retry_args(args)

        self._cancel_requested = False
        self.current_item_id = item.video_id
        self.current_merging_id = None
        self.stdout_buffer = ""
        self.stderr_buffer = ""
        self._saw_download_progress = False
        self._last_process_output = ""
        self._last_process_error = ""
        self._process_subtitle_only = effective_subtitle_only
        self._process_is_subtitle_retry = subtitle_only

        current_number = self._playlist_item_index + 1
        total = len(metadata.items)
        if active.get("subtitle_only_mode"):
            self.total_progress_label.setText(
                f"正在处理第 {current_number} 个视频的字幕，共 {total} 个"
            )
            self.filename_label.setText(f"准备下载字幕: {item.title}")
            self.status_label.setText(f"正在使用 {PLAYLIST_CLIENT} 解析字幕...")
        else:
            self.total_progress_label.setText(
                f"正在下载第 {current_number} 个视频，共 {total} 个"
            )
            self.filename_label.setText(f"准备下载: {item.title}")
            self.status_label.setText(f"正在使用 {PLAYLIST_CLIENT} 解析视频...")
            if not effective_subtitle_only and (self._media_round, self._media_attempt) != (1, 1):
                self.status_label.setText(f"{self._media_attempt_context()}：正在解析下载地址")
        self._append_output_log(
            f"[{current_number}/{total}] {item.title}\n"
            f"固定客户端：{PLAYLIST_CLIENT}"
            f"{'（仅下载字幕）' if active.get('subtitle_only_mode') else ''}"
        )
        logging.debug(f"播放列表条目下载参数: {args}")
        self.process.start(active["program"], args)
        self._set_download_button_cancel_mode()
        self.back_button.setEnabled(True)

    def _start_subtitle_probe(self, item, retry_count=0):
        """后台读取当前条目的作者字幕清单。"""
        if self._subtitle_probe_in_progress:
            return

        active = self._active_download_start
        if not active:
            return

        self._subtitle_probe_in_progress = True
        self._subtitle_probe_retry_count = retry_count
        self.current_item_id = item.video_id
        self.status_label.setText("正在读取可用字幕清单...")
        self._append_output_log("正在读取当前视频的作者字幕清单...")
        threading.Thread(
            target=self._run_subtitle_probe,
            args=(item, active),
            daemon=True,
        ).start()

    def _run_subtitle_probe(self, item, active):
        process = None
        special_args = [
            "--extractor-args",
            f"youtubepot-bgutilscript:server_home={active['pot_server_home']}",
            "--extractor-args",
            f"youtube:player_client={PLAYLIST_CLIENT}",
        ]
        args = build_subtitle_probe_args(
            item.url,
            special_args=special_args,
            browser="firefox" if playlist_client_requires_cookies() else None,
        )
        command = [active["program"], *args]
        env = os.environ.copy()
        bin_dir = str(Path(active["program"]).parent)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

        try:
            process = subprocess.Popen(
                command,
                cwd=active["output_path"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
            self._subtitle_probe_process = process
            if self._cancel_requested or self._active_download_start is not active:
                process.kill()
                process.communicate()
                return
            stdout, stderr = process.communicate(timeout=120)
            if self._cancel_requested:
                return
            if process.returncode != 0:
                self.subtitle_probe_finished.emit(
                    item.video_id, None, extract_failure_detail(stdout, stderr),
                )
                return

            subtitles, automatic = parse_subtitle_metadata(stdout)
            selection = select_subtitle_languages(
                subtitles,
                automatic,
                active.get("subtitle_groups") or (),
                allow_automatic=False,
            )
            self.subtitle_probe_finished.emit(item.video_id, selection, "")
        except subprocess.TimeoutExpired:
            if process:
                process.kill()
                process.communicate()
            self.subtitle_probe_finished.emit(item.video_id, None, "读取字幕清单超时")
        except Exception as exc:
            self.subtitle_probe_finished.emit(item.video_id, None, str(exc))
        finally:
            if self._subtitle_probe_process is process:
                self._subtitle_probe_process = None

    def _handle_subtitle_probe_finished(self, video_id, selection, error):
        """保存精确字幕标签，然后启动当前条目的媒体下载。"""
        if not self._subtitle_probe_in_progress or self._cancel_requested:
            return
        self._subtitle_probe_in_progress = False

        active = self._active_download_start
        metadata = self._playlist_metadata
        if not active or metadata is None:
            return
        if self._playlist_item_index >= len(metadata.items):
            return
        if metadata.items[self._playlist_item_index].video_id != video_id:
            return

        if selection is None:
            retry_count = getattr(self, "_subtitle_probe_retry_count", 0)
            if should_retry_subtitle_probe(
                "", error, retry_count, "读取字幕清单超时" in error,
            ):
                self._start_subtitle_probe(metadata.items[self._playlist_item_index], retry_count + 1)
                message = (f"字幕清单 DNS 解析失败或读取超时，正在重新读取"
                           f"（{retry_count + 2}/{MAX_YOUTUBE_RECOVERY_RETRIES + 1}）")
                self.status_label.setText(message)
                self._append_output_log(f"⚠️ {message}")
                return
            active["subtitle_tags_by_video_id"][video_id] = ()
            self._set_subtitle_status(
                video_id,
                "failed",
                "subtitle_probe_failed",
                error or "字幕清单读取失败",
            )
            self._append_output_log(f"⚠️ 字幕清单读取失败，继续下载视频：{error}")
        else:
            active["subtitle_tags_by_video_id"][video_id] = selection.languages
            if selection.languages:
                self._set_subtitle_status(video_id, "pending")
            else:
                self._set_subtitle_status(
                    video_id,
                    "unavailable",
                    "subtitle_unavailable",
                    "没有所选语言的作者字幕",
                )
            for message in selection.messages:
                self._append_output_log(f"字幕选择：{message}")

        self._start_active_download_process(refresh_pot_cache=False)

    def _advance_playlist_item(self):
        """切换到下一个播放列表条目。"""
        self._playlist_item_index += 1
        self._item_recovery_count = 0
        self._media_round = 1
        self._media_attempt = 1
        self._subtitle_recovery_count = 0
        self._process_subtitle_only = False
        self._process_is_subtitle_retry = False
        self._start_active_download_process()

    def _finish_playlist_download(self, cancelled=False):
        """结束逐条播放列表任务并恢复界面。"""
        if not cancelled:
            self._append_download_summary()
        self._set_download_button_idle()
        self.back_button.setEnabled(True)
        self._active_download_start = None
        self._playlist_metadata = None
        if cancelled:
            self.status_label.setText("已取消")
        else:
            failed_count = sum(
                1 for state in self.item_states.values() if state.get("status") == "failed"
            )
            self.status_label.setText("下载完成" if failed_count == 0 else f"下载完成，失败 {failed_count} 个")

    def _handle_output_scroll_changed(self, _value):
        """????????????????????"""
        scrollbar = self.output_text.verticalScrollBar()
        self._output_auto_scroll = scrollbar.value() >= scrollbar.maximum()

    def _append_output_log(self, text):
        """???????????????????"""
        if not text:
            return

        should_scroll = self._output_auto_scroll
        self.output_text.append(text)
        if should_scroll:
            scrollbar = self.output_text.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())

    def _set_download_button_cancel_mode(self):
        """将主按钮切换为取消下载。"""
        self.download_button.setEnabled(True)
        self.download_button.setText("取消下载")

    def _set_download_button_idle(self):
        """将主按钮恢复为开始下载。"""
        self.download_button.setEnabled(True)
        self.download_button.setText("开始下载")

    def save_current_url(self):
        """保存当前URL到收藏夹"""
        current_url = self.url_combo.currentText().strip()
        if not current_url:
            return
        
        # 如果输入的是完整格式(标题 - URL)，提取URL部分
        if " - http" in current_url:
            current_url = current_url.split(" - ")[-1]
        
        saved_items = self.config.config.get('saved_playlists', [])
        # 检查URL是否已保存
        if any(item['url'] == current_url for item in saved_items):
            QMessageBox.information(self, "提示", "此URL已经保存在收藏夹中")
            return
        
        # 检查是否是特殊的系统播放列表
        if "list=LL" in current_url:
            title = "我喜欢的视频"
            self._save_with_title(current_url, title)
            return
        elif "list=WL" in current_url:
            title = "稍后观看"
            self._save_with_title(current_url, title)
            return
        
        try:
            # 显示正在获取标题的提示
            self.status_label.setText("正在获取播放列表信息，请耐心等待...")
            self.save_url_button.setEnabled(False)
            self.url_combo.setEnabled(False)
            
            # 设置请求头和超时
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            
            # 发起请求获取标题
            response = requests.get(current_url, timeout=10, headers=headers)
            response.raise_for_status()
            
            # 解析页面获取标题
            soup = BeautifulSoup(response.text, 'html.parser')
            title = soup.title.string
            
            if not title:
                raise ValueError("无法获取标题")
            
            title = title.strip()
            if "- YouTube" in title:
                title = title.replace("- YouTube", "").strip()
            
            # 保存到配置
            saved_items.append({
                'url': current_url,
                'title': title
            })
            self.config.config['saved_playlists'] = saved_items
            self.config.save_config()
            
            # 更新下拉列表
            self.url_combo.addItem(f"{title} - {current_url}")
            QMessageBox.information(self, "成功", "播放列表已保存到收藏夹")
            
        except requests.Timeout:
            # 超时处理
            reply = QMessageBox.question(
                self,
                "获取标题超时",
                """获取播放列表标题超时，是否重试？

点击"是"重新尝试获取，点击"否"使用URL作为标题保存。""",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.save_current_url()  # 重试
                return
            else:
                self._save_with_title(current_url, title)
                
        except requests.RequestException as e:
            # 网络请求错误
            QMessageBox.warning(
                self,
                "网络错误",
                f"无法连接到YouTube，请检查网络连接。\n错误信息：{str(e)}\n\n"
                "已使用URL作为标题保存。"
            )
            self._save_with_title(current_url, title)
            
        except Exception as e:
            # 其他错误
            QMessageBox.warning(
                self,
                "错误",
                f"获取标题失败：{str(e)}\n\n"
                "可能的原因：\n"
                "1. 网络连接不稳定\n"
                "2. URL格式不正确\n"
                "3. 播放列表不存在或已被删除\n"
                "4. 需要登录才能访问此内容\n\n"
                "已使用URL作为标题保存。"
            )
            self._save_with_title(current_url, title)
            
        finally:
            # 恢复界面状态
            self.status_label.setText("")
            self.save_url_button.setEnabled(True)
            self.url_combo.setEnabled(True)

    def _save_with_title(self, url, title):
        """使用指定标题保存URL"""
        saved_items = self.config.config.get('saved_playlists', [])
        saved_items.append({
            'url': url,
            'title': title
        })
        self.config.config['saved_playlists'] = saved_items
        self.config.save_config()
        self.url_combo.addItem(f"{title} - {url}")
        QMessageBox.information(self, "成功", "播放列表已保存到收藏夹")

    def manage_saved_urls(self):
        """管理已保存的URL"""
        dialog = SavedURLsDialog(self.config, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            # 重新加载URL列表
            self.url_combo.clear()
            saved_items = self.config.config.get('saved_playlists', [])
            for item in saved_items:
                self.url_combo.addItem(f"{item['title']} - {item['url']}", item['url'])

    def on_url_changed(self, text):
        """URL改变时更新保存按钮状态"""
        # 如果URL已经保存，改变保存按钮的图标
        saved_items = self.config.config.get('saved_playlists', [])
        is_saved = text.strip() in [item['url'] for item in saved_items]
        self.save_url_button.setIcon(
            self.style().standardIcon(
                QStyle.StandardPixmap.SP_DialogSaveButton if not is_saved
                else QStyle.StandardPixmap.SP_DialogApplyButton
            )
        )

    def _is_valid_youtube_url(self, url):
        """验证是否是有效的YouTube URL"""
        url = url.lower()  # 转换为小写进行比較
        return ('youtube.com' in url or 'youtu.be' in url) and url.startswith('http')
    
    def set_window_icon(self):
        """设置窗口图标"""
        try:
            from pathlib import Path
            icon_paths = [
                Path(__file__).parent.parent.parent / "icons" / "app_icon.ico",
                Path(__file__).parent.parent.parent / "icons" / "app_icon.png",
                Path(__file__).parent.parent.parent / "icons" / "icon_256x256.png"
            ]
            
            for icon_path in icon_paths:
                if icon_path.exists():
                    icon = QIcon(str(icon_path))
                    self.setWindowIcon(icon)
                    logging.debug(f"已设置播放列表窗口图标: {icon_path}")
                    return
                    
            logging.warning("播放列表窗口未找到图标文件")
        except Exception as e:
            logging.error(f"设置播放列表窗口图标失败: {e}") 
