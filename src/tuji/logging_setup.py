"""本地日志与脱敏（防止把令牌与完整用户路径写入日志）。"""

import logging
import re
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

_TOKEN_RE = re.compile(r"(?i)(token[\"'=\s:]{1,4})([A-Za-z0-9_\-]{8,})")
_COOKIE_RE = re.compile(r"(?i)(tuji_session=)([A-Za-z0-9_\-]{8,})")
_WIN_USER_RE = re.compile(r"(?i)([A-Z]:\\Users\\)[^\\\s/]+")
_POSIX_USER_RE = re.compile(r"(/Users/|/home/)[^/\s]+")


def redact_text(text: str) -> str:
    text = _TOKEN_RE.sub(r"\1<redacted>", text)
    text = _COOKIE_RE.sub(r"\1<redacted>", text)
    text = _WIN_USER_RE.sub(r"\1<user>", text)
    text = _POSIX_USER_RE.sub(r"\1<user>", text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        if record.exc_info:
            msg += "\n" + redact_text("".join(traceback.format_exception(*record.exc_info)))
        return redact_text(msg)


def configure_logging(log_dir: Path) -> logging.Logger:
    logger = logging.getLogger("tuji")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    current_dir = getattr(logger, "_tuji_log_dir", None)
    if current_dir != log_dir:
        for h in list(logger.handlers):
            if isinstance(h, RotatingFileHandler):
                logger.removeHandler(h)
                h.close()
        handler = RotatingFileHandler(
            log_dir / "tuji.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        setattr(logger, "_tuji_log_dir", log_dir)
    if not any(getattr(h, "_tuji_console", False) for h in logger.handlers):
        ch = logging.StreamHandler()
        ch.setFormatter(RedactingFormatter("%(levelname)s %(message)s"))
        setattr(ch, "_tuji_console", True)
        logger.addHandler(ch)
    return logger


def close_logging() -> None:
    """关闭并移除文件日志句柄（释放文件占用，保证退出后数据目录可移动/清理）。"""
    logger = logging.getLogger("tuji")
    for h in list(logger.handlers):
        if isinstance(h, RotatingFileHandler):
            logger.removeHandler(h)
            try:
                h.flush()
                h.close()
            except OSError:
                pass
    if hasattr(logger, "_tuji_log_dir"):
        delattr(logger, "_tuji_log_dir")
