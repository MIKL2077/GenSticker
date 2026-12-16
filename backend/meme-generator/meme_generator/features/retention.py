"""Reclaim one owner's oldest finished day without deleting source media.

The caller holds storage.exclusive. Plan the entire admission first: a request
that cannot fit even after reclaiming history must not destroy any history.
"""
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from .store import root

_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _safe(path, directory):
    path, directory = Path(path), Path(directory)
    try:
        if not path.is_relative_to(directory) or path.is_symlink():
            return False
        return all(not p.is_symlink() for p in [directory, *path.parents] if p.is_relative_to(root())) and path.resolve().is_relative_to(directory.resolve())
    except (OSError, ValueError):
        return False


def _day(stamp):
    return datetime.fromtimestamp(stamp, ZoneInfo('Asia/Shanghai')).date().isoformat()


def _assets_paths(row):
    directory = root() / 'private' / row['user_id']
    path = Path(row['path'])
    if not _ID.fullmatch(row['id']) or path.parent != directory or path.name not in {row['id']+'.png', row['id']+'.selected.png'} or not _safe(path, directory):
        return set()
    return {path, path.with_suffix('.subject.png'), path.with_suffix('.analysis.json'), root()/'history_thumbs'/(row['id']+'.jpg')}


def _result_paths(db, row):
    if not _ID.fullmatch(row['id']):
        return set()
    directory = root()/'private'/row['user_id']/row['id']
    paths = {Path(value) for result in db.execute('SELECT path,preview FROM results WHERE job_id=?', (row['id'],)) for value in result if _safe(value, directory)}
    if _safe(directory, root()/'private'/row['user_id']) and directory.is_dir():
        paths.update(p for p in directory.rglob('*') if _safe(p, directory) and p.is_file())
    return paths


def _studio_paths(identifier):
    if not _ID.fullmatch(identifier):
        return set()
    return {root()/'studio_results'/identifier, root()/'studio_replays'/(identifier+'.json')}


def snapshot(db, user_id, protected_jobs=(), protected_assets=()):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    jobs = [dict(r) for r in db.execute('SELECT * FROM jobs')]
    studio = [dict(r) for r in db.execute('SELECT * FROM studio_jobs')] if 'studio_jobs' in tables else []
    assets = [dict(r) for r in db.execute('SELECT * FROM assets')]
    active = {r['id'] for r in jobs+studio if r['status'] in ('queued','running')}
    protected = set(protected_jobs) | active
    parents = {r['job_id']: r['parent_id'] for r in db.execute('SELECT job_id,parent_id FROM job_variations')}
    # Variations carry cumulative exclusion snapshots. Only the directly used
    # parent is needed; protecting its ancestry would pin every rerolled batch.
    protected.update(parents[i] for i in active if i in parents)
    candidates = []
    for kind, rows in [('recommend', jobs), ('studio', studio)]:
        for row in rows:
            if row['user_id'] == user_id and row['status'] in ('completed','failed') and row['id'] not in protected and (kind != 'studio' or row['kind'] in ('manual','livegif')):
                candidates.append((_day(row['created']), kind, row['id']))
    referenced = {r['asset_id'] for r in jobs}
    for row in assets:
        # A freshly uploaded photo may be between upload and createJob on a
        # second device. Preserve the existing 24-hour source lifetime.
        if row['user_id'] == user_id and row['id'] not in referenced and row['id'] not in protected_assets and row['created'] < time.time()-86400:
            candidates.append((_day(row['created']), 'asset', row['id']))
    return {'user_id': user_id, 'jobs': jobs, 'studio': studio, 'assets': assets, 'candidates': sorted(candidates), 'protected_assets': set(protected_assets)}


def plan(db, state, recommendations, studio, orphan_assets, *, keep_fresh=True):
    remaining = [r for r in state['jobs'] if r['id'] not in recommendations]
    refs = {r['asset_id'] for r in remaining}
    removed_refs = {r['asset_id'] for r in state['jobs'] if r['id'] in recommendations}
    assets = {r['id'] for r in state['assets'] if r['user_id'] == state['user_id'] and r['id'] not in refs and r['id'] not in state['protected_assets'] and r['id'] in (removed_refs | orphan_assets) and (not keep_fresh or r['created'] < time.time()-86400)}
    paths = set()
    for row in state['jobs']:
        if row['id'] in recommendations:
            paths.update(_result_paths(db, row))
    for identifier in studio:
        paths.update(_studio_paths(identifier))
    for row in state['assets']:
        if row['id'] in assets:
            paths.update(_assets_paths(row))
    retained_assets = {r['id'] for r in state['assets'] if r['id'] not in assets}
    for identifier in removed_refs-refs-state['protected_assets']-retained_assets:
        if _ID.fullmatch(identifier):
            paths.add(root()/'history_thumbs'/(identifier+'.jpg'))
    # A shared path still referenced by any account is never reclaimed.
    paths -= _retained_paths(db,state,recommendations,studio,assets)
    paths = {p for p in paths if _safe(p, root())}
    from .storage import size
    billed_thumbs = {r['id'] for r in state['assets'] if r['user_id']==state['user_id']}
    # user_usage no longer bills a thumbnail once its 24-hour asset row has
    # expired. Still unlink that orphan, but do not grant unearned quota space.
    freed = sum(size(p) for p in paths if p.parent != root()/'history_thumbs' or p.stem in billed_thumbs)
    payload = sum(len(r['payload'].encode()) for r in state['studio'] if r['id'] in studio)
    return {'recommendations': set(recommendations), 'studio': set(studio), 'assets': assets, 'paths': paths, 'freed': freed+payload}



def _retained_paths(db,state,recommendations,studio,assets):
    remaining=[r for r in state['jobs'] if r['id'] not in recommendations]
    retained={Path(value) for row in remaining for result in db.execute('SELECT path,preview FROM results WHERE job_id=?',(row['id'],)) for value in result}
    for row in remaining:
        if _ID.fullmatch(row['asset_id']):
            retained.add(root()/'history_thumbs'/(row['asset_id']+'.jpg'))
    for row in state['assets']:
        if row['id'] not in assets:
            retained.update(_assets_paths(row))
            retained.add(Path(row['path']))
    for row in state['studio']:
        if row['id'] not in studio:
            retained.update(_studio_paths(row['id']))
    return retained


def apply(db, selected):
    # Ledgers are intentionally absent: history deletion never refunds ingress,
    # generation admissions, daily quotas or AI attempts.
    with db:
        for identifier in selected['recommendations']:
            for table in ('results','job_variations'):
                db.execute(f'DELETE FROM {table} WHERE job_id=?', (identifier,))
            db.execute('DELETE FROM jobs WHERE id=?', (identifier,))
        for identifier in selected['studio']:
            db.execute('DELETE FROM studio_jobs WHERE id=?', (identifier,))
            db.execute('DELETE FROM studio_views WHERE job_id=?', (identifier,))
        for identifier in selected['assets']:
            db.execute('DELETE FROM assets WHERE id=?', (identifier,))
    for path in selected['paths']:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # Admission re-measures files; failed unlinks grant no space.


def reclaim(db, user_id, used, incoming, capacity, *, job=False, photo=False, protected_jobs=(), protected_assets=()):
    from .storage import limit
    # Most result-file writes need no cleanup or global reference scan.
    count_jobs = db.execute('SELECT count(*) FROM jobs WHERE user_id=?',(user_id,)).fetchone()[0] if job else 0
    if job and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_jobs'").fetchone():
        count_jobs += db.execute('SELECT count(*) FROM studio_jobs WHERE user_id=?',(user_id,)).fetchone()[0]
    count_photos = db.execute('SELECT count(*) FROM assets WHERE user_id=?',(user_id,)).fetchone()[0] if photo else 0
    if used+incoming <= capacity and (not job or count_jobs < limit('USER_JOB_LIMIT',200)) and (not photo or count_photos < limit('USER_PHOTO_LIMIT',100)):
        return
    state = snapshot(db, user_id, protected_jobs, protected_assets)
    jobs = sum(r['user_id'] == user_id for r in state['jobs']+state['studio'])
    photos = sum(r['user_id'] == user_id for r in state['assets'])
    job_limit, photo_limit = limit('USER_JOB_LIMIT',200), limit('USER_PHOTO_LIMIT',100)
    fits = lambda selected, reserve=0: used-selected['freed']+incoming+reserve <= capacity and (not job or jobs-len(selected['recommendations'])-len(selected['studio']) < job_limit) and (not photo or photos-len(selected['assets']) < photo_limit)
    empty = plan(db, state, set(), set(), set())
    if fits(empty):
        return
    rec, manual, assets = set(), set(), set()
    for _, kind, identifier in state['candidates']:
        {'recommend':rec, 'studio':manual, 'asset':assets}[kind].add(identifier)
    maximum = plan(db, state, rec, manual, assets)
    if not fits(maximum):
        raise HTTPException(413 if used+incoming > capacity else 409, '当前正在使用的素材和任务仍占满空间，暂时无法自动腾出足够容量，请稍后重试')
    reserve = min(8*1024*1024, capacity//20, max(0,capacity-incoming-used+maximum['freed']))
    rec, manual, assets = set(), set(), set()
    days = sorted({item[0] for item in state['candidates']})
    for day in days:
        for stamp, kind, identifier in state['candidates']:
            if stamp == day:
                {'recommend':rec, 'studio':manual, 'asset':assets}[kind].add(identifier)
        selected = plan(db, state, rec, manual, assets)
        if fits(selected, reserve):
            apply(db, selected)
            return


def delete_finished(db, user_id, identifier, kind):
    state = snapshot(db, user_id)
    rows = state['jobs'] if kind == 'recommend' else state['studio']
    row = next((r for r in rows if r['id'] == identifier and r['user_id'] == user_id), None)
    if not row:
        raise HTTPException(404, '任务不存在或已过期')
    if row['status'] in ('queued','running'):
        raise HTTPException(409, '请等待生成完成后删除')
    if kind == 'recommend' and not any(item[1:] == ('recommend',identifier) for item in state['candidates']):
        raise HTTPException(409, '这批作品仍被制作中的任务使用，请稍后再删除')
    apply(db, plan(db,state,{identifier} if kind=='recommend' else set(),{identifier} if kind=='studio' else set(),set(),keep_fresh=False))


def expire(db, user_id, stamp):
    """Use the same ownership and active-reference rules for scheduled expiry."""
    state = snapshot(db,user_id)
    rec, studio, assets = set(), set(), set()
    rows = {r['id']: r for r in state['jobs']+state['studio']+state['assets']}
    for _, kind, identifier in state['candidates']:
        if rows[identifier]['created'] < stamp-(86400 if kind=='asset' else 7*86400):
            {'recommend':rec,'studio':studio,'asset':assets}[kind].add(identifier)
    # Template/publish job metadata expires too; its authored templates and
    # shared artwork remain. These rows are never automatic capacity victims.
    studio.update(r['id'] for r in state['studio'] if r['user_id']==user_id and r['status'] not in ('queued','running') and r['created']<stamp-7*86400)
    selected=plan(db,state,rec,studio,assets)
    active_assets={r['asset_id'] for r in state['jobs'] if r['status'] in ('queued','running')}
    surviving={r['asset_id'] for r in state['jobs'] if r['id'] not in rec}
    for row in state['assets']:
        if row['user_id']==user_id and row['created']<stamp-86400 and row['id'] not in active_assets:
            selected['assets'].add(row['id'])
            paths=_assets_paths(row)
            if row['id'] in surviving:
                paths.discard(root()/'history_thumbs'/(row['id']+'.jpg'))
            # Do not follow a malformed cross-account path shared by another row.
            if not any(other['id']!=row['id'] and other['path']==row['path'] for other in state['assets']):
                selected['paths'].update(paths)
    selected['paths'] -= _retained_paths(db,state,selected['recommendations'],selected['studio'],selected['assets'])
    selected['paths'] = {p for p in selected['paths'] if _safe(p,root())}
    apply(db,selected)

