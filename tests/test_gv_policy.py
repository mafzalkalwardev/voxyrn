"""Google Voice multi-line policy and pacing defaults."""
from src.account_pacing import AccountPacer
from src.gv_policy import MULTI_LINE_WARNING, effective_gv_concurrency, gv_allow_multi_line


def test_multi_line_defaults_off(monkeypatch):
    monkeypatch.delenv("GV_ALLOW_MULTI_LINE", raising=False)
    assert gv_allow_multi_line() is False
    assert effective_gv_concurrency(7) == 1


def test_multi_line_opt_in(monkeypatch):
    monkeypatch.setenv("GV_ALLOW_MULTI_LINE", "1")
    assert gv_allow_multi_line() is True
    assert effective_gv_concurrency(3) == 3
    assert "Acceptable Use Policy" in MULTI_LINE_WARNING


def test_pacing_defaults_are_conservative():
    pacer = AccountPacer()
    assert pacer.min_gap_s() == 60
    assert pacer.max_per_hour() == 15


def test_selector_table_exported():
    from src.google_voice import SELECTOR_TABLE

    assert "call_button" in SELECTOR_TABLE
    assert "hangup_button" in SELECTOR_TABLE
    assert SELECTOR_TABLE["call_button"]
