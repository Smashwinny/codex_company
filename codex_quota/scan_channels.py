"""飞书个人应用、微信 ClawBot 扫码与私聊。只在用户发起绑定时轮询。"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import tempfile
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from threading import Event, Lock
from typing import Callable

from .net import https_context
from .sysdirs import cache_dir

FEISHU = "https://accounts.feishu.cn/oauth/v1/app/registration"
OPEN = "https://open.feishu.cn/open-apis"
WEIXIN = "https://ilinkai.weixin.qq.com"
FIELDS = {"feishu_dm": ("client_id", "client_secret", "open_id"),
          "weixin": ("baseurl", "bot_token", "ilink_user_id")}


class PairError(Exception):
    """仅携带可展示的提示，禁止输出响应内容。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _trusted(url: str, suffix: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme == "https" and parsed.netloc == parsed.hostname
                and parsed.netloc.endswith("." + suffix))
    except ValueError:
        return False


def valid_binding(channel: str, data: object) -> bool:
    return (channel in FIELDS and isinstance(data, dict)
            and all(isinstance(data.get(k), str) and data[k].strip() for k in FIELDS[channel])
            and (channel != "weixin" or _trusted(data["baseurl"], "weixin.qq.com")))


def _request(url, payload=None, *, headers=None, form=False, timeout=10):
    data = None
    if isinstance(payload, bytes):
        data = payload
    elif payload is not None:
        data = (urllib.parse.urlencode(payload) if form else json.dumps(payload, ensure_ascii=False)).encode()
    req = urllib.request.Request(url, data, headers or {})
    if data and not form and not req.has_header("Content-type"):
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=https_context()))
    try:
        response = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # 飞书在授权等待期也可能返回 400。
        if not form or exc.code != 400:
            exc.close()
            raise
        response = exc
    with response:
        result = json.loads(response.read(131072))
    if not isinstance(result, dict):
        raise PairError("绑定失败，请检查网络或重试")
    return result


def _wx_headers(token=""):
    # 与腾讯 openclaw-weixin 2.4.10 的 iLink 协议版本对应。
    headers = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(0x02040A),
               "AuthorizationType": "ilink_bot_token",
               "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode()}
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def _feishu(stop, show):
    init = _request(FEISHU, {"action": "init"}, form=True)
    if "client_secret" not in init.get("supported_auth_methods", []):
        raise PairError("当前账号或平台不支持扫码绑定")
    start = _request(FEISHU, {"action": "begin", "archetype": "PersonalAgent",
                              "auth_method": "client_secret", "request_user_info": "open_id"}, form=True)
    url = start["verification_uri_complete"]
    if not _trusted(url, "feishu.cn"):
        raise PairError("当前账号或平台不支持扫码绑定")
    show(url + ("&" if "?" in url else "?") + "from=onboard")
    delay = max(1, int(start.get("interval") or 5))
    end = time.monotonic() + min(600, int(start.get("expire_in") or 600))
    while not stop.wait(delay) and time.monotonic() < end:
        result = _request(FEISHU, {"action": "poll", "device_code": start["device_code"]}, form=True)
        info = result.get("user_info") or {}
        if info.get("tenant_brand") == "lark":
            raise PairError("当前账号或平台不支持扫码绑定")
        if result.get("client_secret"):
            return {"client_id": result["client_id"], "client_secret": result["client_secret"],
                    "open_id": info.get("open_id")}
        error = result.get("error")
        if error == "slow_down":
            delay += 5
        elif error == "access_denied":
            raise PairError("授权已取消")
        elif error == "expired_token":
            break
        elif error != "authorization_pending":
            raise PairError("绑定失败，请检查网络或重试")
    raise PairError("二维码已失效，请重新扫码")


def _weixin(stop, show, verify):
    base = WEIXIN
    start = _request(base + "/ilink/bot/get_bot_qrcode?bot_type=3",
                     {"local_token_list": []}, headers=_wx_headers())
    show(start["qrcode_img_content"])
    end = time.monotonic() + 480
    code = ""
    while not stop.wait(1) and time.monotonic() < end:
        args = {"qrcode": start["qrcode"]}
        if code:
            args["verify_code"] = code
            code = ""
        try:
            result = _request(base + "/ilink/bot/get_qrcode_status?" + urllib.parse.urlencode(args),
                              headers=_wx_headers(), timeout=35)
        except TimeoutError:
            continue
        status = result.get("status")
        if status == "confirmed":
            return {"baseurl": (result.get("baseurl") or base).rstrip("/"),
                    "bot_token": result["bot_token"], "ilink_user_id": result["ilink_user_id"]}
        if status == "scaned_but_redirect":
            base = "https://" + result["redirect_host"]
            if not _trusted(base, "weixin.qq.com"):
                break
        elif status == "need_verifycode":
            code = verify()
            if not code:
                raise PairError("授权已取消")
        elif status == "binded_redirect":
            raise PairError("微信已绑定，请检查现有机器人")
        elif status not in ("wait", "scaned"):
            break
    raise PairError("二维码已失效，请重新扫码")


def pair(channel: str, stop: Event, show: Callable, verify: Callable) -> dict:
    result = _feishu(stop, show) if channel == "feishu_dm" else _weixin(stop, show, verify)
    if stop.is_set() or not valid_binding(channel, result):
        raise PairError("未取得接收人，请重新绑定")
    return result


class ImageError(Exception):
    """图片预处理或平台拒绝上传，尚未发出消息。"""


def _feishu_upload(token: str, png: bytes, timeout: float) -> str:
    boundary = uuid.uuid4().hex
    form = (f'--{boundary}\r\nContent-Disposition: form-data; name="image_type"\r\n\r\nmessage\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="quota.png"\r\n'
            'Content-Type: image/png\r\n\r\n').encode() + png + f"\r\n--{boundary}--\r\n".encode()
    result = _request(OPEN + "/im/v1/images", form, headers={
        "Authorization": "Bearer " + token, "Content-Type": "multipart/form-data; boundary=" + boundary
    }, timeout=timeout)
    if result.get("code") != 0 or not (result.get("data") or {}).get("image_key"):
        raise ImageError("飞书图片上传失败，请检查应用图片权限")
    return result["data"]["image_key"]


def send_direct(channel: str, data: dict, body: str, timeout: float, *,
                png: bytes | None = None, fallback: bool = False) -> bool:
    if not valid_binding(channel, data):
        return False
    if channel == "weixin":
        return send_weixin(data, body, timeout, png=png, fallback=fallback)
    auth = _request(OPEN + "/auth/v3/tenant_access_token/internal",
                    {"app_id": data["client_id"], "app_secret": data["client_secret"]}, timeout=timeout)
    if auth.get("code") != 0 or not auth.get("tenant_access_token"):
        return False
    token = auth["tenant_access_token"]
    kind, content = "text", {"text": body}
    if png:
        try:
            content = {"image_key": _feishu_upload(token, png, timeout)}
            kind = "image"
        except Exception as exc:
            _log.warning("飞书图片上传失败 %s", type(exc).__name__)
            if not fallback:
                raise ImageError("飞书图片上传失败，请检查应用图片权限") from None
    result = _request(OPEN + "/im/v1/messages?receive_id_type=open_id",
                      {"receive_id": data["open_id"], "msg_type": kind,
                       "content": json.dumps(content, ensure_ascii=False)},
                      headers={"Authorization": "Bearer " + token}, timeout=timeout)
    return result.get("code") == 0


class WeixinError(Exception):
    """只向界面传递固定提示，不带原始回执。"""


_session_lock = Lock()
_log = logging.getLogger("codex_quota.notify")
_WX_BASE = {"channel_version": "2.4.10", "bot_agent": "codex-quota"}


def _session_path(data: dict) -> Path:
    key = hashlib.sha256(data["bot_token"].encode()).hexdigest()[:16]
    return Path(cache_dir()) / f"wx-session-{key}.json"


def forget_session(data: dict) -> None:
    try:
        _session_path(data).unlink(missing_ok=True)
    except OSError:
        _log.warning("微信会话缓存清理失败")


def _store_session(path: Path, session: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
            json.dump(session, f)
        os.replace(f.name, path)
    except OSError:
        _log.warning("微信会话缓存写入失败")


def _check_wx(result: dict, stage: str) -> None:
    for field in ("ret", "errcode"):
        code = result.get(field, 0)
        if type(code) is not int or code != 0:
            _log.warning("微信 %s 失败 code=%s", stage, code if type(code) is int else "?")
            if code == -14:
                raise WeixinError("微信登录已过期，请重新扫码")
            raise WeixinError("微信请求失败，请给 ClawBot 发一句话后重试")


def _wx_context(data: dict, timeout: float) -> str:
    # 仅发送时短查一次，不持续监听。仅取本人会话凭据和增量游标，不保存聊天内容。
    path = _session_path(data)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            saved = {}
    except (OSError, ValueError):
        saved = {}
    context = saved.get("context_token")
    cursor = saved.get("get_updates_buf", "")
    try:
        result = _request(data["baseurl"] + "/ilink/bot/getupdates",
                          {"get_updates_buf": cursor, "base_info": _WX_BASE},
                          headers=_wx_headers(data["bot_token"]), timeout=min(timeout, 1.5 if context else 4))
    except (TimeoutError, urllib.error.URLError) as exc:
        # 长轮询没有新消息时会超时，仍可复用已有会话。
        if not context and not isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise
    else:
        _check_wx(result, "getupdates")
        for item in result.get("msgs") or []:
            if not isinstance(item, dict) or item.get("from_user_id") != data["ilink_user_id"]:
                continue
            token = item.get("context_token")
            if isinstance(token, str) and token:
                context = token
        session = {"context_token": context, "get_updates_buf": result.get("get_updates_buf") or cursor}
        if session != saved:
            _store_session(path, session)
    if not isinstance(context, str) or not context:
        raise WeixinError("请先在微信给 ClawBot 发一句话，再点测试")
    return context


def _encrypt_image(png: bytes) -> tuple[bytes, bytes]:
    # 微信 iLink 图片协议：上传填充后的密文，消息体引用下载参数。
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = secrets.token_bytes(16)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(png) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    encrypted = cipher.update(padded) + cipher.finalize()
    return key, encrypted


def _wx_image_item(data: dict, png: bytes, timeout: float) -> dict:
    key, encrypted = _encrypt_image(png)
    filekey = secrets.token_hex(16)
    meta = {"filekey": filekey, "media_type": 1, "to_user_id": data["ilink_user_id"],
            "rawsize": len(png), "rawfilemd5": hashlib.md5(png, usedforsecurity=False).hexdigest(),
            "filesize": len(encrypted), "no_need_thumb": True, "aeskey": key.hex(), "base_info": _WX_BASE}
    upload = _request(data["baseurl"] + "/ilink/bot/getuploadurl", meta,
                      headers=_wx_headers(data["bot_token"]), timeout=timeout)
    _check_wx(upload, "getuploadurl")
    url = upload.get("upload_full_url")
    if not url and upload.get("upload_param"):
        url = "https://novac2c.cdn.weixin.qq.com/c2c/upload?" + urllib.parse.urlencode(
            {"encrypted_query_param": upload["upload_param"], "filekey": filekey})
    if not url or not _trusted(url, "weixin.qq.com"):
        raise WeixinError("微信图片上传失败")
    req = urllib.request.Request(url, encrypted, {"Content-Type": "application/octet-stream"})
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=https_context()))
    with opener.open(req, timeout=timeout) as response:
        param = response.headers.get("x-encrypted-param")
        if response.status != 200 or not param:
            raise WeixinError("微信图片上传失败")
    media = {"encrypt_query_param": param, "aes_key": base64.b64encode(key.hex().encode()).decode(),
             "encrypt_type": 1}
    return {"type": 2, "image_item": {"media": media, "mid_size": len(encrypted)}}


def send_weixin(data: dict, body: str, timeout: float = 8, *, png: bytes | None = None,
                fallback: bool = False) -> bool:
    if not valid_binding("weixin", data):
        raise WeixinError("未取得接收人，请重新绑定")
    with _session_lock:
        context = _wx_context(data, timeout)
    item = {"type": 1, "text_item": {"text": body}}
    if png:
        try:
            item = _wx_image_item(data, png, timeout)
        except Exception as exc:
            _log.warning("微信图片上传失败 %s", type(exc).__name__)
            if not fallback:
                raise WeixinError("微信图片上传失败") from None
    msg = {"from_user_id": "", "to_user_id": data["ilink_user_id"], "client_id": uuid.uuid4().hex,
           "message_type": 2, "message_state": 2, "context_token": context,
           "item_list": [item]}
    result = _request(data["baseurl"] + "/ilink/bot/sendmessage",
                      {"msg": msg, "base_info": _WX_BASE},
                      headers=_wx_headers(data["bot_token"]), timeout=timeout)
    _check_wx(result, "sendmessage")
    if not result.get("message_id"):
        _log.warning("微信未返回消息编号，投递未确认")
        raise WeixinError("微信未返回消息编号，请检查手机，未收到请先回复机器人")
    _log.info("微信已返回消息编号")
    return True
