import pytest

from avrae_ls.__main__ import _summarize_mismatch
from avrae_ls.config import AvraeLSConfig
from avrae_ls.runtime.context import ContextBuilder
from avrae_ls.runtime.runtime import MockExecutor
from avrae_ls.testing._common import value_matches
from avrae_ls.testing.alias_tests import AliasTestError, parse_alias_tests, run_alias_tests


def test_strict_nested_comparison_and_diff():
    expected = {"items": [{"name": "/H.*/"}]}
    actual = {"items": [{"name": "HP", "extra": 1}, {"name": "MP"}]}
    assert value_matches(expected, actual)
    assert not value_matches(expected, actual, strict=True)
    assert _summarize_mismatch(expected, actual, strict=True) == (
        {"items": [{"extra": "<missing>"}, "<missing>"]},
        {"items": [{"extra": 1}, {"name": "MP"}]},
    )
    assert value_matches({"items": []}, {"items": []}, strict=True)
    assert not value_matches({"items": []}, {"items": [1]}, strict=True)


@pytest.mark.asyncio
async def test_alias_strict_embed_and_blank_expected(tmp_path):
    (tmp_path / "status.alias").write_text('!alias status embed -title "Report"')
    path = tmp_path / "status.alias-test"
    path.write_text(
        "!status\n---\ntitle: /Rep.*/\n---\ncheck_strict: false\n"
        "!status\n---\ntitle: /Rep.*/\n---\ncheck_strict: true\n"
        "!status\n---\ntitle: /Rep.*/\ndescription: null\nfooter: null\nthumbnail: null\n"
        "image: null\ncolor: null\ntimeout: null\nfields: []\n---\ncheck_strict: true\n"
        "!status\n---\n---\ncheck_strict: true\n"
    )
    config = AvraeLSConfig.default(tmp_path)
    results = await run_alias_tests(parse_alias_tests(path), ContextBuilder(config), MockExecutor(config.service))
    assert [result.passed for result in results] == [True, False, True, True]


def test_alias_rejects_non_boolean_check_strict(tmp_path):
    (tmp_path / "status.alias").write_text("!alias status echo ok")
    path = tmp_path / "status.alias-test"
    path.write_text("!status\n---\nok\n---\ncheck_strict: null\n")
    with pytest.raises(AliasTestError, match="check_strict.*boolean"):
        parse_alias_tests(path)
