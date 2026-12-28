#!/usr/bin/env python3
"""兼容旧的脚本路径和指向它的 wnoise 软链接。"""

from wnoise.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
