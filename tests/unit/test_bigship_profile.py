"""BigShip ``user_profile_data`` → MerchantProfile mapping."""

from app.integrations.bigship_vaas.identity import profile_from_bigship
from app.modules.merchant.router import _full_name


def test_personal_fields_win_over_company_fields() -> None:
    p = profile_from_bigship({
        "cust_id": 7, "first_name": "Asha", "last_name": "Rao", "email_id": "asha@x.in", "company_email_id": "co@x.in",
        "mobile_no": "9876543210", "company_mobile_no": "9000000000", "company_name": "Asha Fashions",
        "company_website_url": "https://asha.in",
    })
    assert (p.first_name, p.last_name, p.email, p.mobile, p.business_name, p.website) == (
        "Asha", "Rao", "asha@x.in", "9876543210", "Asha Fashions", "https://asha.in")


def test_company_fields_fill_gaps_and_blanks_are_none() -> None:
    p = profile_from_bigship({"cust_id": 7, "first_name": " ", "email_id": None, "company_email_id": "co@x.in",
                              "mobile_no": "null", "company_mobile_no": "9000000000"})
    assert p.first_name is None and p.email == "co@x.in" and p.mobile == "9000000000" and p.business_name is None


def test_full_name_does_not_repeat_last_name() -> None:
    assert _full_name("Asha Rao", "Rao") == "Asha Rao"
    assert _full_name("Asha", "Rao") == "Asha Rao"
    assert _full_name(None, None) is None
