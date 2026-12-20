"""Unit tests for hankpdf._environment.

The probes return controlled versions so the tests can run on any host.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hankpdf._environment import (
    QPDF_FLOOR,
    TESSERACT_FLOOR,
    EnvironmentReport,
    assert_environment_ready,
    get_environment_report,
    parse_qpdf_version,
    parse_tesseract_version,
)
from hankpdf.exceptions import EnvironmentError as HankEnvError


@pytest.fixture(autouse=True)
def isolated_report(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    get_environment_report.cache_clear()
    monkeypatch.delenv("HANKPDF_SKIP_ENV_CHECK", raising=False)
    monkeypatch.setattr("hankpdf._environment._probe", lambda tool, parse: (TESSERACT_FLOOR, None))
    monkeypatch.setattr("hankpdf._environment._libqpdf_version", lambda: QPDF_FLOOR)
    yield
    get_environment_report.cache_clear()


def test_parse_tesseract_version_handles_real_output() -> None:
    raw = "tesseract 5.3.4\n leptonica-1.84.1\n  libgif 5.2.1 ..."
    assert parse_tesseract_version(raw) == "5.3.4"


def test_parse_qpdf_version_handles_real_output() -> None:
    raw = "qpdf version 11.6.4\nRun qpdf --copyright to see ...\n"
    assert parse_qpdf_version(raw) == "11.6.4"


def test_parse_qpdf_version_returns_none_on_garbage() -> None:
    assert parse_qpdf_version("not a version string") is None


def test_assert_environment_ready_raises_when_tesseract_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "hankpdf._environment._probe",
        lambda tool, parse: (None, "missing") if tool == "tesseract" else ("1.0", None),
    )
    with pytest.raises(HankEnvError) as excinfo:
        assert_environment_ready()
    failures = excinfo.value.failures
    assert any(f.component == "tesseract" and f.reason == "missing" for f in failures)


def test_assert_environment_ready_raises_when_qpdf_below_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("hankpdf._environment._libqpdf_version", lambda: "11.3.0")
    with pytest.raises(HankEnvError) as excinfo:
        assert_environment_ready()
    qpdf_failure = next(f for f in excinfo.value.failures if f.component == "qpdf")
    assert qpdf_failure.reason == "below-floor"
    assert qpdf_failure.found == "11.3.0"
    assert qpdf_failure.required == QPDF_FLOOR


def test_get_environment_report_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    tools: list[str] = []

    def version_for(tool, parse):
        tools.append(tool)
        return TESSERACT_FLOOR, None

    monkeypatch.setattr("hankpdf._environment._probe", version_for)
    assert get_environment_report() is get_environment_report()
    assert tools == ["tesseract", "jbig2"]


def test_skip_env_check_via_envvar(monkeypatch: pytest.MonkeyPatch) -> None:
    get_environment_report.cache_clear()
    monkeypatch.setenv("HANKPDF_SKIP_ENV_CHECK", "1")
    monkeypatch.setattr("shutil.which", lambda _t: None)
    report = assert_environment_ready()
    assert report.failures == ()


def test_environment_report_is_frozen() -> None:
    get_environment_report.cache_clear()
    report = EnvironmentReport(
        python_version="3.14.0",
        platform="linux",
        tesseract=None,
        qpdf=None,
        jbig2enc=None,
        openjpeg_via_pillow=None,
        pdfium_revision=None,
        pillow_max_image_pixels=0,
        failures=(),
    )
    with pytest.raises(AttributeError):
        report.python_version = "x"  # type: ignore[misc]


@pytest.mark.parametrize("version", [None, "available", "2.5.3"])
def test_doctor_rejects_unverified_openjpeg(monkeypatch, capsys, version) -> None:
    from hankpdf.cli.main import main

    monkeypatch.setattr("hankpdf._environment._probe_openjpeg", lambda: ("available", None))
    monkeypatch.setattr("hankpdf._environment._openjpeg_version", lambda: version)
    assert main(["--doctor"]) == 41
    assert "openjpeg:" in capsys.readouterr().out
    with pytest.raises(HankEnvError):
        assert_environment_ready()


def test_doctor_allows_absent_optional_encoder(monkeypatch) -> None:
    from hankpdf.cli.main import main

    monkeypatch.setattr(
        "hankpdf._environment._probe",
        lambda tool, parse: (None, "missing") if tool == "jbig2" else (TESSERACT_FLOOR, None),
    )
    assert main(["--doctor"]) == 0
