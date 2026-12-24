from decimal import Decimal

import pytest

from src.config import Settings, load_settings
from src.domain.money import (
    amount_to_cents,
    cents_to_amount,
    format_percent,
    percent,
    quantize_cent,
    ratio,
    sum_amounts,
    to_decimal,
)
from src.logging_utils import scrub


class TestMoney:
    def test_cents_conversion_roundtrip(self):
        assert cents_to_amount(59661) == Decimal("596.61")
        assert amount_to_cents("596.61") == 59661
        assert amount_to_cents("0.005") == 1  # 按分四舍五入
        assert quantize_cent("5966.1000000") == Decimal("5966.10")

    def test_zero_denominator_returns_none_not_zero(self):
        assert ratio(1, 0) is None
        assert percent(0, 0) is None
        assert format_percent(10, 0) is None

    def test_contribution_margin_percent(self):
        assert percent(300, 850) == Decimal("35.29")

    def test_weighted_total_is_not_row_mean(self):
        # 两行花费 100/300、归因销售 800/300：真实 ACOS 合计 400/1100=36.36%，行均值 56.25%
        weighted = percent(100 + 300, 800 + 300)
        row_mean = (percent(100, 800) + percent(300, 300)) / 2
        assert weighted == Decimal("36.36")
        assert weighted != row_mean.quantize(Decimal("0.01"))

    def test_fx_conversion_precision(self):
        assert quantize_cent(Decimal("1400") / Decimal("7")) == Decimal("200.00")

    def test_sum_amounts(self):
        assert sum_amounts(["0.1", "0.2", Decimal("1.005")]) == Decimal("1.31")

    @pytest.mark.parametrize("bad", [None, "", "   ", True, "abc"])
    def test_rejects_invalid_numbers(self, bad):
        with pytest.raises(ValueError):
            to_decimal(bad)


class TestConfigAndScrub:
    def test_settings_repr_hides_secrets(self):
        settings = Settings(erp_app_id="admin", erp_app_secret="S3cret!", llm_api_key="K3y!")
        assert "S3cret!" not in repr(settings)
        assert "K3y!" not in repr(settings)
        summary = settings.public_summary()
        assert "S3cret!" not in str(summary) and "K3y!" not in str(summary)

    def test_load_settings_from_mapping(self):
        settings = load_settings(
            {"ERP_APP_ID": "admin", "ERP_APP_SECRET": "pw", "ERP_VERIFY_SSL": "false", "ERP_MAX_RETRIES": "3"},
            load_dotenv_file=False,
        )
        assert settings.erp_credentials_ready() is True
        assert settings.erp_verify_ssl is False
        assert settings.erp_max_retries == 3
        assert settings.write_side_enabled is False

    def test_verify_ssl_defaults_true(self):
        settings = load_settings({}, load_dotenv_file=False)
        assert settings.erp_verify_ssl is True
        assert settings.erp_credentials_ready() is False

    def test_scrub_masks_tokens_and_passwords(self):
        text = 'Authorization: Bearer abcdefghijklmnop {"access_token": "tok-123456789", "appSecret": "pw"}'
        cleaned = scrub(text, secrets=("pw",))
        assert "abcdefghijklmnop" not in cleaned
        assert "tok-123456789" not in cleaned
        assert "pw" not in cleaned
