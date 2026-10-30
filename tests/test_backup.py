"""迁移包导出/检查测试。"""

from __future__ import annotations

from app.backup import export_archive, inspect_archive
from app.db import Database


async def test_backup_export_and_inspect(tmp_path):
    db = Database(tmp_path / "app.db")
    await db.init()
    await db.upsert_account("主号", "unb=1; _m_h5_tk=tok_1")
    archive = tmp_path / "backup.tar.gz"

    info = export_archive(
        db.path, archive, key_path=tmp_path / "cookie.key", include_key=False,
        include_media=False,
    )
    assert info["format"] == "xianyu-auto-reply-backup"
    assert info["db"]["counts"]["accounts"] == 1
    assert archive.exists()

    checked = inspect_archive(archive)
    assert checked["format"] == "xianyu-auto-reply-backup"
    assert checked["db"]["counts"]["accounts"] == 1
    assert checked["includes_key"] is False
