"""Local image validation and WeChat text moderation."""
import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict
from io import BytesIO

import httpx
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials
from PIL import Image, ImageSequence
from pydantic import BaseModel, Field

from ..account import connection, current_user
from ..safe_images import open_image

router = APIRouter(prefix='/content')
VIOLATION = '所发布内容含违规信息'
UNAVAILABLE = '内容检查暂时不可用，请稍后重试'
_origin = 'https://api.weixin.qq.com'
_token = {'value': '', 'expires': 0}
_tokens_lock = threading.Lock()
_cache_lock = threading.Lock()
_passes = OrderedDict()
_slots = threading.BoundedSemaphore(4)
log = logging.getLogger(__name__)


def user_for_text(request):
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not token:
        raise HTTPException(401, '请先微信登录再提交文字')
    return current_user(HTTPAuthorizationCredentials(scheme=scheme, credentials=token))


def _access_token(client, expired=None):
    with _tokens_lock:
        if time.monotonic() < _token['expires'] and _token['value'] != expired:
            return _token['value']
        appid, secret = os.getenv('WX_APPID'), os.getenv('WX_APP_SECRET')
        if not appid or not secret:
            raise HTTPException(503, UNAVAILABLE)
        reply = client.post(_origin + '/cgi-bin/stable_token', json={
            'appid': appid, 'secret': secret, 'grant_type': 'client_credential',
            'force_refresh': expired is not None,
        }).json()
        value = reply.get('access_token')
        if not value:
            raise HTTPException(503, UNAVAILABLE)
        _token.update(value=value, expires=time.monotonic() + max(0, int(reply['expires_in']) - 180))
        return value


def _check(cache_key, *, payload):
    """Only text is sent to WeChat. Require an explicit pass."""
    with _cache_lock:
        if _passes.get(cache_key, 0) > time.monotonic():
            return
    if not _slots.acquire(timeout=4):
        raise HTTPException(503, UNAVAILABLE)
    try:
        with httpx.Client(timeout=10) as client:
            token = _access_token(client)
            for attempt in range(2):
                reply = client.post(_origin + '/wxa/msg_sec_check',
                                    params={'access_token': token}, json=payload).json()
                code = reply.get('errcode')
                if code not in (40001, 40014, 42001) or attempt:
                    break
                token = _access_token(client, expired=token)
        suggestion = (reply.get('result') or {}).get('suggest')
        if code == 87014 or suggestion in ('risky', 'review'):
            log.info('wechat text check blocked')
            raise HTTPException(422, VIOLATION)
        if type(code) is not int or code != 0 or suggestion != 'pass':
            log.warning('wechat text check unavailable code=%s', code)
            raise HTTPException(503, UNAVAILABLE)
        with _cache_lock:
            _passes[cache_key] = time.monotonic() + 300
            _passes.move_to_end(cache_key)
            if len(_passes) > 1024:
                _passes.popitem(last=False)
        log.info('wechat text check pass')
    except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(503, UNAVAILABLE) from None
    finally:
        _slots.release()


def strings(value):
    if isinstance(value, str):
        if value.strip():
            yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from strings(item)
    elif isinstance(value, dict):
        yield from strings(list(value.values()))


def check_text(values, user, scene=4):
    content = '\n'.join(strings(values))
    if not content:
        return
    if isinstance(user, Request):
        user = user_for_text(user)
    db = connection()
    try:
        row = db.execute('SELECT openid FROM users WHERE id=?', (user['id'],)).fetchone()
    finally:
        db.close()
    if not row:
        raise HTTPException(401, '请先微信登录再提交文字')
    openid = row['openid']
    for offset in range(0, len(content), 2400):
        chunk = content[offset:offset+2400]
        key = ('text', scene, hashlib.sha256((openid + '\0' + chunk).encode()).digest())
        _check(key, payload={'version': 2, 'scene': scene, 'openid': openid, 'content': chunk})


def check_image(raw):
    """Check image integrity locally, without classifying the depicted content."""
    try:
        with open_image(BytesIO(raw)) as source:
            # open_image bounds the format, pixels and number of frames. Force
            # decoding here so a corrupt later frame cannot pass as a valid GIF.
            for frame in ImageSequence.Iterator(source):
                frame.load()
    except (ValueError, OSError, SyntaxError, EOFError, Image.DecompressionBombError):
        raise HTTPException(422, '图片无法检查，请缩小或重新选择') from None


@router.post('/image', status_code=204)
async def image_upload(file: UploadFile = File(...)):
    raw = await file.read(10 * 1024 * 1024 + 1)
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(413, '图片过大，请缩小后重试')
    await run_in_threadpool(check_image, raw)


class TextCheck(BaseModel):
    texts: list[str] = Field(max_length=32)


@router.post('/text', status_code=204)
def text_upload(params: TextCheck, request: Request):
    if sum(map(len, params.texts)) > 40000:
        raise HTTPException(413, '文字过长')
    check_text(params.texts, request)
