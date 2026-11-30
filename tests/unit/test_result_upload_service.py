"""Safe result-bundle extraction and the capped agent log."""
import io
import tarfile

import pytest

from app.exceptions import ValidationError
from app.services import result_upload_service as svc


def _tar(entries: dict[str, bytes | None], *, symlink: str | None = None, absolute: bool = False) -> io.BytesIO:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in entries.items():
            if data is None:
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
                continue
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        if symlink:
            info = tarfile.TarInfo(symlink)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)
    buf.seek(0)
    return buf


def test_member_name_rules():
    assert svc.is_safe_member_name("summary.csv")
    assert svc.is_safe_member_name("eqp_logs/ep1.csv")
    assert not svc.is_safe_member_name("/etc/passwd")
    assert not svc.is_safe_member_name("../x")
    assert not svc.is_safe_member_name("a/../../x")
    assert not svc.is_safe_member_name("C:\\x")
    assert not svc.is_safe_member_name("")
    assert not svc.is_safe_member_name("a\x00b")


def test_extract_regular_files_and_dirs(tmp_path):
    dest = tmp_path / "job"
    report = svc.extract_bundle(str(dest), _tar({"summary.csv": b"a,b\n1,2\n", "logs/": None,
                                                 "checkpoints/last.pt": b"PT"}))
    assert report.files == 2 and report.bytes == len(b"a,b\n1,2\n") + 2
    assert (dest / "summary.csv").read_bytes() == b"a,b\n1,2\n"
    assert (dest / "checkpoints" / "last.pt").read_bytes() == b"PT" and (dest / "logs").is_dir()
    # A second upload overwrites files but keeps the rest.
    svc.extract_bundle(str(dest), _tar({"summary.csv": b"new"}))
    assert (dest / "summary.csv").read_bytes() == b"new" and (dest / "checkpoints" / "last.pt").exists()


@pytest.mark.parametrize("entries", [{"../evil.txt": b"x"}, {"/abs.txt": b"x"}, {"ok/../../evil": b"x"}])
def test_extract_rejects_path_escapes(tmp_path, entries):
    dest = tmp_path / "job"
    with pytest.raises(ValidationError):
        svc.extract_bundle(str(dest), _tar(entries))
    assert not (tmp_path / "evil.txt").exists() and not list(dest.rglob("evil*"))


def test_extract_rejects_links_devices_and_garbage(tmp_path):
    dest = tmp_path / "job"
    with pytest.raises(ValidationError):
        svc.extract_bundle(str(dest), _tar({"ok.txt": b"x"}, symlink="link"))
    with pytest.raises(ValidationError):
        svc.extract_bundle(str(dest), io.BytesIO(b"this is not a tarball"))
    assert not (dest / "link").exists()


def test_extract_enforces_size_caps(tmp_path):
    dest = tmp_path / "job"
    big = _tar({"big.bin": b"0" * 5000})
    with pytest.raises(ValidationError):  # archive bytes over the cap
        svc.extract_bundle(str(dest), io.BytesIO(big.getvalue()), max_bytes=100)
    with pytest.raises(ValidationError):  # unpacked bytes over the cap (archive compresses well)
        svc.extract_bundle(str(dest), io.BytesIO(big.getvalue()), max_bytes=len(big.getvalue()) + 1)
    assert not (dest / "big.bin").exists()
    assert svc.extract_bundle(str(dest), io.BytesIO(big.getvalue()), max_bytes=10_000).bytes == 5000


def test_extract_caps_member_count_and_name_length(tmp_path, monkeypatch):
    dest = tmp_path / "job"
    monkeypatch.setattr(svc, "MAX_MEMBERS", 2)
    with pytest.raises(ValidationError):
        svc.extract_bundle(str(dest), _tar({"a": b"1", "b": b"2", "c": b"3"}))
    assert not (dest / "c").exists()
    with pytest.raises(ValidationError):
        svc.extract_bundle(str(dest), _tar({"x" * 300: b"1"}))
    assert not svc.is_safe_member_name("d/" + "y" * 256)
    assert not svc.is_safe_member_name("e/" * 600 + "f")


def test_extract_needs_a_result_dir():
    with pytest.raises(ValidationError):
        svc.extract_bundle(None, io.BytesIO(b""))


def test_log_append_tail_and_cap(tmp_path):
    result_path = str(tmp_path / "job")
    assert svc.append_log_lines(result_path, ["one", "two\n", "three\r\n"]) == 3
    assert svc.read_log_tail(result_path, 10) == (["one", "two", "three"], False)
    assert svc.read_log_tail(result_path, 2) == (["two", "three"], True)
    # Over the cap the oldest lines are dropped, keeping whole lines.
    svc.append_log_lines(result_path, [f"line-{i:03d}" for i in range(50)], max_bytes=60)
    lines, _ = svc.read_log_tail(result_path, 100)
    assert lines[-1] == "line-049" and all(line.startswith("line-") for line in lines)
    assert svc.log_path(result_path).stat().st_size <= 60
    assert svc.read_log_tail(str(tmp_path / "missing"), 5) == ([], False)
    with pytest.raises(ValidationError):
        svc.append_log_lines(None, ["x"])
