"""Guard that every vendored file under src/ctx/_vendor/ is recorded in THIRD_PARTY_NOTICES.md."""
from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _vendor_files() -> list[str]:
    vendor_dir = ROOT / "src" / "ctx" / "_vendor"
    return sorted(
        p.relative_to(ROOT).as_posix()
        for p in vendor_dir.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    )


def test_every_vendor_file_is_listed_in_third_party_notices():
    notices_path = ROOT / "THIRD_PARTY_NOTICES.md"
    assert notices_path.is_file(), "THIRD_PARTY_NOTICES.md is missing"
    notices = notices_path.read_text(encoding="utf-8")

    vendor_files = _vendor_files()
    assert vendor_files, "expected files under src/ctx/_vendor/"
    missing = [rel for rel in vendor_files if rel not in notices]
    assert not missing, (
        "files under src/ctx/_vendor/ missing from THIRD_PARTY_NOTICES.md: "
        f"{missing}"
    )


def test_scip_notice_records_verified_origin_version_and_license():
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "https://github.com/scip-code/scip" in notices
    assert "v0.10.0" in notices
    assert "1c2b6db7e560d5233c944f36e4ac1377cc6963fc" in notices
    assert "Apache License" in notices and "Version 2.0, January 2004" in notices

    proto_sha = hashlib.sha256(
        (ROOT / "src" / "ctx" / "_vendor" / "scip.proto").read_bytes()
    ).hexdigest()
    assert proto_sha in notices


def test_third_party_notices_shipped_in_wheel_and_sdist_config():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    hatch = pyproject["tool"]["hatch"]["build"]["targets"]
    assert hatch["wheel"]["force-include"].get("THIRD_PARTY_NOTICES.md") == "ctx/THIRD_PARTY_NOTICES.md"
    assert "THIRD_PARTY_NOTICES.md" in hatch["sdist"]["include"]

    dist_script = (ROOT / "scripts" / "check_distribution.py").read_text(encoding="utf-8")
    assert '"ctx/THIRD_PARTY_NOTICES.md"' in dist_script
    assert '"THIRD_PARTY_NOTICES.md"' in dist_script
