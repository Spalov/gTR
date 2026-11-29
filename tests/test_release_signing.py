import hashlib
import json
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "packaging"))
    return import_module("build_release")


def builder_child(builder, script, *args, optimize=False):
    utilities = import_module("packaging.utils")
    directories = (Path(builder.__file__).parent, Path(utilities.__file__).resolve().parents[1])
    bootstrap = "import sys\nsys.path[:0] = sys.argv[1:3]\ndel sys.argv[1:3]\n"
    flags = ["-B", "-O"] if optimize else ["-B"]
    return subprocess.run([sys.executable, *flags, "-c", bootstrap + script, *map(str, directories), *map(str, args)],
                          capture_output=True, text=True, timeout=30, check=False)


def test_native_executables_are_signed_before_ctest(builder, monkeypatch, tmp_path):
    sdk = tmp_path / "sdk"
    version = sdk / "lib/cmake/Qt6/Qt6ConfigVersionImpl.cmake"
    version.parent.mkdir(parents=True)
    version.write_text(f'set(PACKAGE_VERSION "{builder.QT_VERSION}")', encoding="ascii")
    version.with_name("Qt6Config.cmake").touch()
    for source, _ in builder.QT_RUNTIME:
        library = sdk / source
        library.parent.mkdir(parents=True, exist_ok=True)
        library.touch()
    commands = []
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setattr(builder, "subprocess", SimpleNamespace(run=lambda args, **_: commands.append(args)))
    compiled = builder.build_native(sdk, signing=SimpleNamespace(sign=lambda exe: commands.append(["sign", exe])))
    assert commands[0][0] == commands[1][0] == "cmake"
    assert "-DBUILD_TESTING=ON" in commands[0]
    assert commands[2:4] == [["sign", compiled / "protocol-test.exe"], ["sign", compiled / "native-integration-test.exe"]]
    assert commands[4][0] == "ctest" and "--no-tests=error" in commands[4]


@pytest.mark.parametrize("status", [0, 43])
def test_release_runs_exact_packaged_launcher_in_isolation(builder, monkeypatch, tmp_path, status):
    portable = tmp_path / "candidate.zip"
    with ZipFile(portable, "w") as package:
        for member in builder.PORTABLE_PROGRAMS:
            package.writestr(f"{builder.NAME}/{member}", member)

    def launch(args, *, cwd, env, **_):
        assert args == [str(cwd / "gTR.exe"), "--health-check"]
        assert all((cwd / name).read_text() == name for name in builder.PORTABLE_PROGRAMS)
        assert Path(env["LOCALAPPDATA"]) == cwd.parent / "profile"
        assert env["QT_QPA_PLATFORM"] == "windows"
        return subprocess.CompletedProcess(args, status)

    monkeypatch.setattr(builder, "subprocess", SimpleNamespace(run=launch))
    if status:
        with pytest.raises(SystemExit, match="Windows Application Control blocked gTR-shell.exe"):
            builder.verify_packaged_launch(portable)
    else:
        builder.verify_packaged_launch(portable)
    assert list(tmp_path.iterdir()) == [portable]


@pytest.mark.parametrize(
    "status,blocked",
    [(None, None), (4551, "blocked gAssets before installation"), (43, "blocked gTR during")],
)
def test_release_checks_bundled_update_center_in_isolation(builder, monkeypatch, tmp_path, status, blocked):
    bundle = import_module("gassets_release")
    package = tmp_path / bundle.GSU_NAME
    package.touch()

    def launch(args, *, cwd, env, **_):
        assert args == [str(tmp_path / "gAssets.exe"), "--verify-install", str(package)]
        assert cwd == tmp_path
        scratch = Path(env["TEMP"])
        assert scratch.is_dir() and scratch.parent == tmp_path
        assert env["TMP"] == env["LOCALAPPDATA"] == str(scratch)
        assert env["QT_QPA_PLATFORM"] == "windows"
        if status == 4551:
            raise OSError(22, "launch blocked", args[0], 4551)
        return subprocess.CompletedProcess(args, status or 0)

    monkeypatch.setattr(bundle, "subprocess", SimpleNamespace(run=launch))
    if blocked:
        with pytest.raises(SystemExit, match=blocked):
            bundle.verify_update_center(tmp_path, package)
    else:
        bundle.verify_update_center(tmp_path, package)
    assert list(tmp_path.iterdir()) == [package]


@pytest.mark.parametrize("matches", [True, False])
def test_gsu_audit_checks_payload_with_python_optimizations(builder, tmp_path, matches):
    release = import_module("gassets_release")
    portable = tmp_path / "synthetic.zip"
    expected = b"synthetic content A"
    payload = expected if matches else b"synthetic content B"
    with ZipFile(portable, "w") as archive:
        archive.writestr(f"{builder.NAME}/gTR.exe", expected)
    with ZipFile(tmp_path / release.GSU_NAME, "w") as archive:
        archive.writestr("payload/gTR.exe", payload)
        archive.writestr("manifest.json", json.dumps({"files": [{
            "path": "gTR.exe", "sha256": hashlib.sha256(expected).hexdigest(), "size": len(expected),
        }]}))
        archive.writestr("manifest.sig", bytes(64))

    script = """
from pathlib import Path
import sys
from audit_beta7 import scan_gsu

portable = Path(sys.argv[1])
matches = sys.argv[2] == "True"
try:
    files = scan_gsu(portable.parent, portable, ())
except ValueError as error:
    if not matches and str(error) == "GSU payload SHA-256 does not match its manifest":
        raise SystemExit(0)
    raise
if matches and files == 1:
    raise SystemExit(0)
raise SystemExit("Invalid GSU payload was accepted by the release audit")
"""
    checked = builder_child(builder, script, portable, matches, optimize=True)
    assert checked.returncode == 0, checked.stderr


@pytest.mark.parametrize("damaged_entry", [None, "manifest.sig", "payload/gTR.exe"])
def test_github_metadata_requires_verified_gsu(builder, tmp_path, damaged_entry):
    release = import_module("gassets_release")
    openssl = release.openssl()
    key = tmp_path / "synthetic-key.pem"
    release.command(openssl, "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", key)
    public = release.public_blob(openssl, key)
    portable = tmp_path / "synthetic.zip"
    with ZipFile(portable, "w") as archive:
        archive.writestr(f"{builder.NAME}/gTR.exe", b"synthetic executable bytes")
    valid = tmp_path / "signed.gsu"
    release.pack(portable, valid, openssl, key, hashlib.sha256(public).hexdigest())
    selected = valid
    if damaged_entry:
        selected = tmp_path / "changed.gsu"
        with ZipFile(valid) as archive, ZipFile(selected, "w") as changed:
            for name in archive.namelist():
                data = archive.read(name)
                changed.writestr(name, bytes([data[0] ^ 1]) + data[1:] if name == damaged_entry else data)

    output = tmp_path / "metadata"
    result = builder_child(builder, "from runpy import run_path\nrun_path(sys.argv.pop(1), run_name='__main__')",
                           release.__file__, "--scratch", tmp_path, "--key-file", key,
                           "--release-ids", "11", "20", "--tag", "synthetic-test", "--published-at", "2026-11-28T12:00:00Z",
                           "--package", selected, "--output", output)
    if damaged_entry:
        assert result.returncode != 0, "Invalid GSU acquired signed release metadata"
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        metadata = json.loads((output / "gassets-release.json").read_bytes())
        assert metadata["package"]["sha256"] == release.sha_file(valid)
        assert len((output / "gassets-release.sig").read_bytes()) == 64
