"""Brand impersonation warnings for campaign scripts."""
from src.brand_guard import brand_impersonation_warnings


def test_warns_when_script_names_another_brand():
    warnings = brand_impersonation_warnings(
        "Hi, this is Alex calling from Spectrum Business about fiber.",
        company_name="Acme Dispatch LLC",
    )
    assert warnings
    assert "Spectrum" in warnings[0]


def test_no_warning_when_brand_matches_company():
    warnings = brand_impersonation_warnings(
        "Hi from Spectrum Business about your account.",
        company_name="Spectrum Business",
    )
    assert warnings == []
