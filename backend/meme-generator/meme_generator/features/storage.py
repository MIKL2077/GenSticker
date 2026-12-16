"""Shared-process storage admission. All writers use one reentrant file lock.

Measure legacy files as well as new ones: a deployment cannot reset quotas by
starting a fresh ledger. Daily ingress survives deletion. Limits are configurable.
"""

import fcntl
import hashlib
import json
import os
import shutil
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from fastapi import HTTPException
from .store import connect, root

_local = threading.local()
_threads = threading.RLock()
MIB = 1024 * 1024


def limit(name, default):
    return max(1, int(os.getenv("GENSTICKER_" + name, str(default))))


@contextmanager
def exclusive():
    with _threads:
        if getattr(_local, "depth", 0):
            yield
            return
        with (root() / "storage.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _local.depth = 1
            try:
                yield
            finally:
                _local.depth = 0
                fcntl.flock(lock, fcntl.LOCK_UN)


def size(path):
    try:
        info = os.stat(path, follow_symlinks=False)
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    except OSError:
        return 0


def asset_refs(spec):
    spec = json.loads(spec) if isinstance(spec, str) else spec
    spec = spec or {}
    refs = {l["value"] for l in spec.get("layers", []) if l.get("type") == "asset"}
    if spec.get("reference_asset"):
        refs.add(spec["reference_asset"])
    if spec.get('animation_asset'):refs.add(spec['animation_asset'])
    for layer in spec.get('layers',[]):
        for field in ['original_asset','mask_asset']:
            if layer.get(field):refs.add(layer[field])
    for layer in spec.get('layers',[]) + [l for f in spec.get('frames',[]) for l in f.get('layers',[])]:
        if recipe := layer.get('expression'):
            refs.update(recipe[field] for field in ['reference_asset','base_asset','mask_asset'])
            refs.update(c['mask_asset'] for c in (recipe.get('controls') or {}).get('components',[]))
    if recipe := spec.get('expression_policy',{}).get('recipe'):
        refs.update(recipe[field] for field in ['reference_asset','base_asset','mask_asset'])
        refs.update(c['mask_asset'] for c in (recipe.get('controls') or {}).get('components',[]))
    for frame in spec.get('frames',[]):
        refs.add(frame['asset'])
        if frame.get('reference_asset'):refs.add(frame['reference_asset'])
        for layer in frame.get('layers',[]):
            if layer.get('type')=='asset':refs.add(layer['value'])
            for field in ['original_asset','mask_asset']:
                if layer.get(field):refs.add(layer[field])
    return {r for r in refs if len(r) == 64 and all(c in "0123456789abcdef" for c in r)}


def user_usage(user_id, db):
    directory = root()
    paths = set()
    extra = 0
    for row in db.execute("SELECT id,path FROM assets WHERE user_id=?", (user_id,)):
        paths.add(Path(row["path"]))
        paths.add(directory / "history_thumbs" / (row["id"] + ".jpg"))
    for meta in (directory / "live_sources").glob("*.json"):
        try:
            if json.loads(meta.read_text()).get("user_id") == user_id:
                paths.update(
                    meta.with_suffix(ext) for ext in (".json", ".jpg", ".media")
                )
        except (OSError, ValueError):
            continue
    tables = {
        r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    count = 0
    if "studio_jobs" in tables:
        for row in db.execute(
            "SELECT id,payload FROM studio_jobs WHERE user_id=?", (user_id,)
        ):
            extra += len(row["payload"].encode())
            paths.add(directory / "studio_results" / row["id"])
            paths.add(directory / "studio_replays" / (row["id"] + ".json"))
    if "studio_templates" in tables:
        for row in db.execute(
            "SELECT spec,metadata FROM studio_templates WHERE user_id=?", (user_id,)
        ):
            count += 1
            extra += len(row["spec"].encode()) + len(row["metadata"].encode())
            paths.update(
                directory / "template_assets" / (ref + ".png")
                for ref in asset_refs(row["spec"])
            )
    # A referenced upload can also be found under private/. Keep only the
    # unresolved references in memory. Legacy files without rows still count.
    unresolved = {os.fspath(p) for p in paths}
    for path, length in _regular_files(directory / "private" / user_id):
        unresolved.discard(path)
        extra += length
    return extra + sum(size(p) for p in unresolved), count


def _regular_files(directory):
    """Inspect each file once. Ignore links and tolerate concurrent removals."""
    pending = [directory]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISREG(info.st_mode):
                            yield entry.path, info.st_size
        except FileNotFoundError:
            continue


def state_usage():
    total = 0
    files = 0
    maximum = limit("STATE_MAX_FILES", 100000)
    for _, length in _regular_files(root()):
        total += length
        files += 1
        if files > maximum:
            break
    return total, files


@contextmanager
def write_guard(
    user_id,
    incoming=0,
    *,
    ingress=0,
    files=1,
    template=False,
    media=False,
    photo=False,
    job=False,
    protected_jobs=(),
    protected_assets=(),
    before_reclaim=None,
    auto_reclaim=True,
):
    if files < 1:
        raise ValueError("expected a positive file reservation")
    with exclusive():
        db = connect()
        try:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS storage_ingress(user_id TEXT NOT NULL,day TEXT NOT NULL,bytes INTEGER NOT NULL,PRIMARY KEY(user_id,day));
            CREATE TABLE IF NOT EXISTS deleted_accounts(user_id TEXT PRIMARY KEY,created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS photo_upload_admissions(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS photo_upload_admissions_owner_time ON photo_upload_admissions(user_id,created);
            CREATE INDEX IF NOT EXISTS photo_upload_admissions_time ON photo_upload_admissions(created);
            """)
            if photo:
                db.execute('INSERT OR IGNORE INTO photo_upload_admissions SELECT id,user_id,created FROM assets WHERE user_id=? AND created>?',(user_id,time.time()-3600))
                db.execute('DELETE FROM photo_upload_admissions WHERE created<?',(time.time()-3600,))
            if db.execute(
                "SELECT 1 FROM deleted_accounts WHERE user_id=?", (user_id,)
            ).fetchone():
                raise HTTPException(401, "账号已注销，请重新登录")
            if media:
                count_media = 0
                for path in (root() / "live_sources").glob("*.json"):
                    try:
                        count_media += (
                            json.loads(path.read_text()).get("user_id") == user_id
                        )
                    except (ValueError, OSError):
                        continue
                if count_media >= limit("USER_MEDIA_LIMIT", 100):
                    raise HTTPException(
                        409, "视频素材数量达到上限，暂时无法自动腾出足够容量，请稍后重试"
                    )
            db.commit()
            used, count = user_usage(user_id, db)
            capacity = limit("USER_STORAGE_BYTES", 256 * MIB)
            if incoming > capacity:
                raise HTTPException(413, "本次素材超过个人空间容量，请先缩小素材")
            if template and count >= limit("USER_TEMPLATE_LIMIT", 100):
                raise HTTPException(409, "自制模板数量达到上限，暂时无法自动腾出足够容量，请稍后重试")
            total_bytes, total_files = state_usage()
            if (
                total_files + files > limit("STATE_MAX_FILES", 100000)
                or os.statvfs(root()).f_favail < 100000 + files - 1
            ):
                raise HTTPException(
                    507, "文件数量接近安全上限，暂缓新写入，请联系维护者整理"
                )
            if shutil.disk_usage(root()).free - incoming < limit(
                "MIN_FREE_BYTES", 10 * 1024**3
            ) or total_bytes + incoming > limit("STATE_MAX_BYTES", 12 * 1024**3):
                raise HTTPException(
                    507, "存储空间正在整理，暂不接收新素材，已有作品仍可领取"
                )
            if ingress:
                budget_id = _ingress_identity(user_id)
                day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))
                old = db.execute(
                    "SELECT bytes FROM storage_ingress WHERE user_id=? AND day=?",
                    (budget_id, day),
                ).fetchone()
                if (old[0] if old else 0) + ingress > limit("DAILY_UPLOAD_BYTES", 300 * MIB):
                    raise HTTPException(
                        429, "今天上传的素材较多，明天再来，已有作品仍可领取"
                    )
            reused = before_reclaim is not None and before_reclaim(db) is False
            needs_reclaim = job or photo or used + incoming > capacity
            if not reused and auto_reclaim and needs_reclaim:
                from .retention import reclaim
                reclaim(db, user_id, used, incoming, capacity, job=job, photo=photo,
                        protected_jobs=protected_jobs, protected_assets=protected_assets)
            # The exclusive lock still covers this admission. Re-measure after
            # any callback or reclaim, even when a deletion may have failed.
            actual = used
            if before_reclaim is not None or needs_reclaim:
                actual, _ = user_usage(user_id, db)
            if not reused and actual + incoming > capacity:
                raise HTTPException(413, "暂时无法腾出足够容量，请稍后重试")
        finally:
            db.close()
        if ingress:
            db = connect()
            try:
                with db:
                    db.execute(
                        "INSERT INTO storage_ingress VALUES(?,?,?) ON CONFLICT(user_id,day) DO UPDATE SET bytes=bytes+excluded.bytes",
                        (budget_id, day, ingress),
                    )
                    db.execute(
                        "DELETE FROM storage_ingress WHERE day<date('now','-31 days')"
                    )
            finally:
                db.close()
        yield


def _ingress_identity(user_id):
    from ..account import connection

    accounts = connection()
    try:
        identity = accounts.execute("SELECT openid FROM users WHERE id=?", (user_id,)).fetchone()
    finally:
        accounts.close()
    return "openid:" + hashlib.sha256(identity[0].encode()).hexdigest() if identity else user_id


def write_bytes(path, raw, user_id):
    with write_guard(user_id, len(raw)):
        path.write_bytes(raw)


def collect_orphans(min_age=86400):
    """Only remove old, unreferenced template artwork, including all versions."""
    with exclusive():
        db = connect()
        try:
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            refs = set()
            for table in ("templates", "template_versions", "studio_templates"):
                if table in tables:
                    for row in db.execute(
                        f"SELECT spec,metadata FROM {table}"
                    ):
                        refs.update(asset_refs(row[0]) if row[0] else set())
                        refs.update(asset_refs(json.loads(row[1])))
        finally:
            db.close()
        removed = 0
        for path in (root() / "template_assets").iterdir() if (root()/'template_assets').exists() else []:
            if path.suffix not in {'.png','.gif'} or path.is_symlink():continue
            if path.stem not in refs and path.stat().st_mtime < time.time() - min_age:
                path.unlink()
                removed += 1
        return removed
