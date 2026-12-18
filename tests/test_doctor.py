"""`workgang doctor` in CI mode (G2, T72): extra checks only when WORKGANG_CI is set."""
from workgang.config import Config
from workgang.doctor import ci_checks, run_checks


def _project(repo, toml):
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text(toml)
    return Config.load(repo)


def test_ci_checks_only_run_in_ci_mode(repo, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("WORKGANG_CI", raising=False)
    assert not any(c.name.startswith("CI:") for c in run_checks(repo))
    monkeypatch.setenv("WORKGANG_CI", "1")
    assert any(c.name.startswith("CI:") for c in run_checks(repo))


def test_ci_checks_flag_lost_work_subscription_and_missing_caps(repo, monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    cfg = _project(repo, '[claude]\nauth = "subscription"\n')
    checks = {c.name: c for c in ci_checks(repo, cfg)}
    assert checks["CI: authentication"].status == "fail"
    assert checks["CI: landing"].status == "fail" and "push_after_merge" in checks["CI: landing"].fix
    assert checks["CI: caps"].status == "warn"
    assert checks["CI: GitHub token"].status == "warn"
    assert checks["CI: checkout"].status == "ok"


def test_ci_checks_pass_for_a_ready_project(repo, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "t")
    cfg = _project(repo, '[git]\nland = "pr"\n[caps.unattended]\nmax_tasks = 3\nmax_usd = 5.0\n')
    assert all(c.status == "ok" for c in ci_checks(repo, cfg))
