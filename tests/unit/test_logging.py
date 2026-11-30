import json
import logging

from app.core.logging import JsonFormatter, mask_text, redact, request_id_var


def test_redact_sensitive_keys_at_depth() -> None:
    data = {
        "store_id": "s1",
        "otp": "123456",
        "refresh_token": "bscr_x",
        "customer": {"phone": "+919800000000", "address": {"line1": "Flat 5"}, "count": 3},
        "headers": [{"Authorization": "Bearer abc"}],
        "first_name": "Aarav",
        "code": "999999",
    }
    out = redact(data)
    assert out["store_id"] == "s1"
    assert out["otp"] == out["refresh_token"] == out["first_name"] == out["code"] == "[REDACTED]"
    assert out["customer"]["phone"] == "[REDACTED]"
    assert out["customer"]["address"] == "[REDACTED]"
    assert out["customer"]["count"] == 3
    assert out["headers"][0]["Authorization"] == "[REDACTED]"


def test_mask_patterns_in_free_text() -> None:
    text = "send to +91 98200 12345 or 9820012345 / 09820012345, mail a.b@example.in, Bearer eyJabc.def"
    masked = mask_text(text)
    assert "98200" not in masked and "9820012345" not in masked
    assert "example.in" not in masked
    assert "eyJabc" not in masked
    assert mask_text("order 1234 total 2499") == "order 1234 total 2499"


def test_json_formatter_output_is_pii_safe() -> None:
    fmt = JsonFormatter(service="bsc", environment="test")
    token = request_id_var.set("req-12345678")
    try:
        record = logging.LogRecord("app.test", logging.INFO, __file__, 1, "otp sent to 9820012345", None, None)
        record.ctx = {"phone": "9820012345", "store_id": "s1"}
        line = json.loads(fmt.format(record))
    finally:
        request_id_var.reset(token)
    assert line["request_id"] == "req-12345678"
    assert "9820012345" not in json.dumps(line)
    assert line["ctx"]["store_id"] == "s1"


def test_exception_logging_omits_message() -> None:
    fmt = JsonFormatter(service="bsc", environment="test")
    try:
        raise ValueError("db password=hunter2 for +919820012345")
    except ValueError:
        import sys

        record = logging.LogRecord("app", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    line = fmt.format(record)
    assert "hunter2" not in line and "9820012345" not in line
    assert "ValueError" in line
