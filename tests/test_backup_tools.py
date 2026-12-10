"""verify-files (used by the restore drill) and the safety behaviour of the backup scripts."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from app import cli
from app.models import Attachment
from app.storage import path_for, save_bytes, verify_attachments
from tests.test_workflow import make_request

ROOT = Path(__file__).resolve().parents[1]


def add_file(db, req, user, data: bytes, name: str = "f.pdf") -> Attachment:
    key, size, sha = save_bytes(data)
    a = Attachment(
        request_id=req.id,
        category="Quote",
        filename=name,
        content_type="application/pdf",
        size_bytes=size,
        sha256=sha,
        storage_key=key,
        uploaded_by_id=user.id,
    )
    db.add(a)
    db.flush()
    return a


def test_verify_attachments_finds_every_kind_of_problem(db, users):
    req = make_request(db, users["requestor"])
    good = add_file(db, req, users["requestor"], b"%PDF good", "good.pdf")
    gone = add_file(db, req, users["requestor"], b"%PDF will vanish", "gone.pdf")
    resized = add_file(db, req, users["requestor"], b"%PDF will grow", "resized.pdf")
    flipped = add_file(db, req, users["requestor"], b"%PDF will flip", "flipped.pdf")
    removed = add_file(db, req, users["requestor"], b"%PDF soft deleted", "removed.pdf")
    removed.removed_at = good.uploaded_at  # soft-deleted files are kept, so they are checked too
    path_for(gone.storage_key).unlink()
    path_for(resized.storage_key).write_bytes(b"%PDF will grow, now longer")
    data = bytearray(path_for(flipped.storage_key).read_bytes())
    data[-1] ^= 1  # same size, one bit changed
    path_for(flipped.storage_key).write_bytes(bytes(data))
    orphan = path_for("f" * 32)
    orphan.write_bytes(b"left over")
    db.commit()

    checked, problems, orphans = verify_attachments(db)
    assert checked == 5
    assert len(problems) == 3
    joined = "\n".join(problems)
    assert "gone.pdf" in joined and "MISSING" in joined
    assert "resized.pdf" in joined and "size is" in joined
    assert "flipped.pdf" in joined and "checksum does not match" in joined
    assert "good.pdf" not in joined and "removed.pdf" not in joined
    assert orphans == ["f" * 32]

    # --quick looks at existence and size only, so it misses the one-bit change
    _, quick_problems, _ = verify_attachments(db, quick=True)
    assert len(quick_problems) == 2 and "flipped.pdf" not in "\n".join(quick_problems)


def test_cli_verify_files_exit_codes(db, users, monkeypatch, capsys):
    monkeypatch.setattr(cli, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    req = make_request(db, users["requestor"])
    a = add_file(db, req, users["requestor"], b"%PDF fine")
    db.commit()
    assert cli.main(["verify-files"]) == 0
    assert "1 file(s) checked; 0 problem(s)" in capsys.readouterr().out
    path_for(a.storage_key).write_bytes(b"%PDF other")
    assert cli.main(["verify-files"]) == 1
    assert "PROBLEM" in capsys.readouterr().out


def test_an_empty_upload_folder_is_not_an_error(db):
    assert verify_attachments(db) == (0, [], [])


@pytest.mark.parametrize("script", ["backup.sh", "restore-drill.sh"])
def test_scripts_are_valid_shell(script):
    assert subprocess.run(["bash", "-n", str(ROOT / "deploy" / script)]).returncode == 0
    assert (ROOT / "deploy" / script).stat().st_mode & 0o111, "executable"


def run_script(script, **env):
    import os

    return subprocess.run(
        ["bash", str(ROOT / "deploy" / script)], capture_output=True, text=True, env={**os.environ, **env}, timeout=30
    )


def test_backup_refuses_dangerous_settings(tmp_path):
    r = run_script("backup.sh", BACKUP_DIR="/")
    assert r.returncode == 1 and "BACKUP_DIR must be set" in r.stderr
    r = run_script("backup.sh", BACKUP_DIR=str(tmp_path), RETENTION_DAYS="30; rm -rf /")
    assert r.returncode == 1 and "whole number" in r.stderr
    assert not list(tmp_path.iterdir()), "nothing created before the settings are validated"


def test_backup_failure_leaves_no_partial_backup_and_marks_the_failure(tmp_path):
    r = run_script("backup.sh", BACKUP_DIR=str(tmp_path), DB_EXEC="false", APP_EXEC="false")
    assert r.returncode == 1 and "BACKUP FAILED" in r.stderr
    assert [p.name for p in tmp_path.iterdir()] == ["LAST_FAILURE"], "no .partial folder left behind"


def test_restore_drill_never_targets_the_live_database(tmp_path):
    r = run_script("restore-drill.sh", BACKUP_DIR=str(tmp_path), DB_NAME="procurement", DRILL_DB_NAME="procurement")
    assert r.returncode == 1 and "must not be the live database" in r.stderr
    r = run_script("restore-drill.sh", BACKUP_DIR=str(tmp_path), DRILL_DB_NAME="x; drop database procurement")
    assert r.returncode == 1 and "may only contain" in r.stderr
    r = run_script("restore-drill.sh", BACKUP_DIR=str(tmp_path))
    assert r.returncode == 1 and "No backups found" in r.stderr


def test_a_stored_checksum_is_a_real_sha256(db, users):
    req = make_request(db, users["requestor"])
    a = add_file(db, req, users["requestor"], b"abc")
    assert a.sha256 == hashlib.sha256(b"abc").hexdigest()


def test_REQ_010_restore_drill_checks_files_as_the_app_role_and_the_host_user():
    """Requirement REQ-010: the drill's file check connects as the app role with the app role's password (pt_admin
    has its own password, so the old default could never sign in), and runs as the user who unpacked the backup,
    who owns the private scratch folder (the image's own user cannot read it)."""
    script = (ROOT / "deploy" / "restore-drill.sh").read_text()
    verify = script[script.index("VERIFY_CMD='") :]
    verify = verify[: verify.index("\nfi")]
    assert 'APP_DB_USER="${APP_DB_USER:-pt_app}"' in script
    assert '"$APP_DB_USER"' in verify and "/run/secrets/db_password" in verify
    assert '"$DB_USER"' not in verify
    assert '--user "$(id -u):$(id -g)"' in verify
