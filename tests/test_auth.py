"""Auth modes: what each needs before sessions start, and the environment it gives Claude Code."""
from workgang import auth
from workgang.config import Config


def cfg(tmp_path, **claude):
    c = Config.load(tmp_path)
    c.data["claude"].update(claude)
    return c


def test_api_key_and_subscription_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "ANTHROPIC_API_KEY" in auth.problem(cfg(tmp_path))
    assert auth.problem(cfg(tmp_path, auth="subscription")) is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert auth.problem(cfg(tmp_path)) is None
    assert auth.session_env(cfg(tmp_path)) == {} and auth.session_env(cfg(tmp_path, auth="subscription")) == {}


def test_unknown_mode_is_refused(tmp_path):
    assert "use one of" in auth.problem(cfg(tmp_path, auth="copilot"))


def test_endpoint_needs_url_and_a_set_key_variable(tmp_path, monkeypatch):
    monkeypatch.delenv("GW_KEY", raising=False)
    assert "base_url" in auth.problem(cfg(tmp_path, auth="endpoint"))
    assert "http" in auth.problem(cfg(tmp_path, auth="endpoint", base_url="gw.example.com"))
    assert "/v1" in auth.problem(cfg(tmp_path, auth="endpoint", base_url="https://gw.example.com/v1"))
    c = cfg(tmp_path, auth="endpoint", base_url="https://gw.example.com/")
    assert "api_key_env" in auth.problem(c)
    c.data["claude"]["api_key_env"] = "GW_KEY"
    assert "GW_KEY isn't set" in auth.problem(c)
    monkeypatch.setenv("GW_KEY", "secret")
    assert auth.problem(c) is None
    c.data["claude"]["auth_header"] = "basic"
    assert "auth_header" in auth.problem(c)


def test_endpoint_env_uses_the_named_key_and_clears_workgangs_own(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "workgangs-own-key")
    monkeypatch.setenv("GW_KEY", "secret")
    c = cfg(tmp_path, auth="endpoint", base_url="https://gw.example.com/", api_key_env="GW_KEY")
    env = auth.session_env(c)
    assert env["ANTHROPIC_BASE_URL"] == "https://gw.example.com"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "secret" and env["ANTHROPIC_API_KEY"] == ""
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "" and "ANTHROPIC_MODEL" not in env
    c.data["claude"]["auth_header"] = "x-api-key"
    env = auth.session_env(c)
    assert env["ANTHROPIC_API_KEY"] == "secret" and env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert auth.tracks_cost(c) and "gw.example.com" in auth.describe(c)


def test_local_defaults_to_ollama_and_needs_a_model(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = cfg(tmp_path, auth="local")
    assert "model" in auth.problem(c)
    c.data["claude"]["model"] = "qwen3-coder"
    assert auth.problem(c) is None
    env = auth.session_env(c)
    assert env["ANTHROPIC_BASE_URL"] == auth.LOCAL_DEFAULT_URL
    assert env["ANTHROPIC_AUTH_TOKEN"] == "local"
    assert env["ANTHROPIC_MODEL"] == env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "qwen3-coder"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert not auth.tracks_cost(c) and "qwen3-coder" in auth.describe(c)
    c.data["claude"]["base_url"] = "http://127.0.0.1:1234"
    assert auth.session_env(c)["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:1234"
