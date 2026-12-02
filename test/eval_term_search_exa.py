"""向后兼容的 Exa 术语搜索评测入口，实际逻辑由 eval_term_search.py 提供。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_term_search  # noqa: E402


def main() -> int:
    argv = list(sys.argv[1:])
    if "--provider" not in argv and "--rescore" not in argv:
        argv = ["--provider", "exa", *argv]
    return eval_term_search.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
