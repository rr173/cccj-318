"""业务错误类型。

所有金额一律以整数「分」存储与传输，浮点无法表示货币，
因此在模型与服务层都做非负整数校验。
"""

from __future__ import annotations


class BusinessError(Exception):
    """业务规则错误，HTTP 层统一转成 4xx 响应。"""

    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class NotFoundError(BusinessError):
    def __init__(self, message: str):
        super().__init__("not_found", message, 404)


class AuthError(BusinessError):
    def __init__(self, message: str = "鉴权失败"):
        super().__init__("unauthorized", message, 401)


class ConflictError(BusinessError):
    def __init__(self, code: str, message: str):
        super().__init__(code, message, 409)
