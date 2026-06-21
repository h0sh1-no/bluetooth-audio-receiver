"""无控制台窗口启动器（双击运行）。

用 .pyw 关联到 pythonw.exe，可在不弹出黑色命令行窗口的情况下启动 GUI。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bt_audio_receiver.gui import main  # noqa: E402

if __name__ == "__main__":
    main()
