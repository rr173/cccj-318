"""测试环境：在导入应用前固定一个独立 SQLite 数据库。

放在 conftest 中可保证无论先收集哪个测试模块，应用都使用同一个测试库。
"""

from __future__ import annotations

import os
import tempfile

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ.setdefault("MALL_REFUND_DB", _tmp.name)
os.environ.setdefault("MALL_ADMIN_KEY", "test-mall-key")
