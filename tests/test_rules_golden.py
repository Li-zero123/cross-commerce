from src.rules.golden import run_golden_selfcheck


def test_golden_selfcheck_all_pass_and_cover_acceptance_codes():
    checks = run_golden_selfcheck()
    failed = [c for c in checks if not c.passed]
    assert failed == [], failed
    codes = {c.code for c in checks}
    assert {
        "ACC-011", "ACC-012", "ACC-013", "ACC-017", "ACC-026", "ACC-028", "ACC-029", "ACC-030",
        "ACC-032", "ACC-033", "ACC-034", "ACC-037", "ACC-038", "ACC-042", "ACC-043", "ACC-045",
    } <= codes
    assert len(checks) >= 16
