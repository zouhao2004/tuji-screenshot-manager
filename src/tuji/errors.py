"""统一业务异常与错误响应模型。"""

from typing import Any


class AppError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message, "retryable": self.retryable},
        }


class ValidationError(AppError):
    def __init__(self, message: str, code: str = "VALIDATION_ERROR") -> None:
        super().__init__(code, message, status=400, retryable=False)


class UnauthorizedError(AppError):
    def __init__(self, message: str = "未授权的本机访问，请通过应用窗口或启动时给出的本地地址打开") -> None:
        super().__init__("UNAUTHORIZED", message, status=401, retryable=False)


class NotFoundError(AppError):
    def __init__(self, message: str = "请求的资源或接口不存在") -> None:
        super().__init__("NOT_FOUND", message, status=404, retryable=False)


class StorageError(AppError):
    def __init__(
        self,
        message: str = "本地数据读写失败，请检查数据目录权限或磁盘剩余空间",
        code: str = "STORAGE_WRITE_FAILED",
    ) -> None:
        super().__init__(code, message, status=500, retryable=True)
