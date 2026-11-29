import pytest

from envload import load_config, parse_env, parse_yaml_subset


def test_env_quotes_comments_and_escapes():
    text = (
        "# comment\n"
        "export NAME = Ada Lovelace   # inline comment\n"
        "PASS=\"pa #ss\\n2\"\n"
        "LIT='raw \\n #kept'\n"
        "EMPTY=\n"
        "URL=http://x.io/#frag\n"
    )
    env = parse_env(text)
    assert env == {"NAME": "Ada Lovelace", "PASS": "pa #ss\n2", "LIT": "raw \\n #kept",
                   "EMPTY": "", "URL": "http://x.io/#frag"}


def test_env_errors_name_the_line():
    with pytest.raises(ValueError, match="line 2"):
        parse_env("A=1\nnot-an-assignment\n")


def test_yaml_nesting_and_dedent():
    y = (
        "app:\n"
        "  name: demo   # comment\n"
        "  debug: false\n"
        "db:\n"
        "  host: 'db.local'\n"
        "  port: 5432\n"
        "  pool:\n"
        "    size: 4\n"
        "  user: \"svc # not a comment\"\n"
        "top: 1\n"
    )
    assert parse_yaml_subset(y) == {
        "app.name": "demo", "app.debug": False, "db.host": "db.local", "db.port": 5432,
        "db.pool.size": 4, "db.user": "svc # not a comment", "top": 1,
    }


def test_precedence_defaults_yaml_dotenv_environ():
    defaults = {"db.host": "localhost", "db.port": 1, "app.debug": False, "app.name": "d"}
    y = "db:\n  host: yaml-host\n  port: 2\napp:\n  name: y\n"
    env_text = "APP_DB__HOST=dotenv-host\nAPP_DB__PORT=3\n"
    environ = {"APP_DB__HOST": "real-host", "APP_APP__DEBUG": "false", "HOME": "/x"}
    cfg = load_config(defaults, y, env_text, environ)
    assert cfg["db.host"] == "real-host"     # environment beats .env beats yaml
    assert cfg["db.port"] == 3 and isinstance(cfg["db.port"], int)
    assert cfg["app.debug"] is False         # "false" must not become True
    assert cfg["app.name"] == "y" and "home" not in cfg
