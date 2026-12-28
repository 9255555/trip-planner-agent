# -*- coding: utf-8 -*-
"""极简 .env 读取（不引入 python-dotenv）。

只有 tools 层（高德 Key）和入口脚本需要它；密钥一律从环境变量或本地 .env 读，
仓库里不放任何 Key（.env 已在 .gitignore 中排除）。
"""
import os
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent.parent
_CACHE: Dict[str, str] = {}


def read_env(path: Path = ROOT / ".env") -> Dict[str, str]:
    if _CACHE:
        return _CACHE
    if not os.path.isfile(path):
        return {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        _CACHE[k.strip()] = v.strip().strip('"').strip("'")
    return _CACHE


def get(key: str, default: str = "") -> str:
    """环境变量优先，其次 .env。"""
    val = os.getenv(key, "").strip()
    return val or read_env().get(key, default)
