from pathlib import Path

from tuji.logging_setup import configure_logging, redact_text


def test_redact_token_and_windows_user_path() -> None:
    raw = r"访问失败 C:\Users\DELL\Desktop\a.png?token=SuperSecretToken123456 cookie tuji_session=AnotherSession98765"
    out = redact_text(raw)
    assert "DELL" not in out
    assert "SuperSecretToken123456" not in out
    assert "AnotherSession98765" not in out
    assert "<user>" in out and "<redacted>" in out


def test_logger_file_is_redacted(tmp_path: Path) -> None:
    logger = configure_logging(tmp_path)
    token = "TokenABCDEFGHIJK123456"
    logger.info("url http://127.0.0.1:8888/?token=%s user=%s", token, r"C:\Users\DELL\secret")
    for h in logger.handlers:
        h.flush()
    content = (tmp_path / "tuji.log").read_text(encoding="utf-8")
    assert token not in content
    assert "DELL" not in content
    assert "127.0.0.1" in content
    logger.info("本地服务已启动：%s:%d", "127.0.0.1", 12345)
