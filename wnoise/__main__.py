"""支持通过 python -m wnoise 运行。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
