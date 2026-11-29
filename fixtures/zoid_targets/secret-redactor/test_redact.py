import json

from redact import REDACTED, redact


def test_bearer_any_case():
    assert redact("Authorization: Bearer abcDEF123456789xyz") == "Authorization: Bearer [REDACTED]"
    assert redact("auth=bearer abcDEF123456789xyz;") == "auth=Bearer [REDACTED];"


def test_provider_keys():
    s = "key sk-proj_ABCDEFGHIJKLMNOPQRST and AKIAABCDEFGHIJKLMNOP here"
    assert redact(s) == f"key {REDACTED} and {REDACTED} here"


def test_json_stays_valid_and_other_fields_untouched():
    doc = {"user": "ada", "password": 'p"a\\ss', "nested": {"token": "t0k", "note": "keep"},
           "api_key": "zzz", "count": 3}
    out = redact(json.dumps(doc))
    back = json.loads(out)
    assert back["password"] == REDACTED and back["nested"]["token"] == REDACTED
    assert back["api_key"] == REDACTED
    assert back["user"] == "ada" and back["nested"]["note"] == "keep" and back["count"] == 3


def test_env_lines_every_line():
    env = "export OPENAI_API_KEY=sk-live\nDB_PASSWORD = hunter2\nPORT=8080\nGITHUB_TOKEN=ghp_x\n"
    assert redact(env) == ("export OPENAI_API_KEY=[REDACTED]\nDB_PASSWORD = [REDACTED]\n"
                           "PORT=8080\nGITHUB_TOKEN=[REDACTED]\n")


def test_url_query_keeps_other_params():
    url = "https://api.x.io/v1/items?page=2&token=abc123&sort=asc#frag"
    assert redact(url) == "https://api.x.io/v1/items?page=2&token=[REDACTED]&sort=asc#frag"


def test_innocent_text_untouched_and_idempotent():
    s = "my keyboard is a monkey=banana; tokens are fun"
    assert redact(s) == s
    once = redact("Bearer abcdefghijkl {\"token\": \"x\"} ?key=1")
    assert redact(once) == once
