"""checkin 运行入口：追加 PushPlus 推送后端 + 适配 GLaDOS 签到 challenge。

用法
----
Workflow 保持 `python pushplus_notify.py` 不变（与原 `pushplus_notify.py` 同名覆盖即可）。

两处运行时补丁（不改 checkin.py，上游更新可直接覆盖）：
1. PushPlus 推送后端：向 PushService.backends 追加 PushPlusBackend。
2. 签到 challenge：覆盖 API._checkin_attempt，签到前先
   GET /api/user/checkin/challenge 取 nonce，等待 2.5s 后
   proof = sha256(f"{nonce}.glados-observe-v1")，
   POST /api/user/checkin（JSON：token + nonce + proof）。
   challenge 获取失败时回退旧协议（表单 {"token": domain}）。

背景
----
2026-11 GLaDOS 签到接口新增 challenge 校验；旧版 checkin.py 仅提交 {"token": domain}，
服务端返回 code=6 "Bot check-in is not allowed (-1 point)."，签到判失败。
"""

import hashlib
import os
import time

import requests

import checkin
from checkin import LogEmoji, PushBackend, PushService, render_payload

logger = checkin.logger

ENV_PUSHPLUS_TOKEN = "PUSHPLUS_TOKEN"
PUSHPLUS_API = "https://www.pushplus.plus/send"

# ---- 签到 challenge 参数（与上游 2026-11-17 版 checkin.py 保持一致） ----
CHALLENGE_PATH = "/api/user/checkin/challenge"
CHALLENGE_SUFFIX = "glados-observe-v1"
CHALLENGE_DELAY_SECONDS = 2.5


# ============================================================================
# 补丁 1：PushPlus 推送后端
# ============================================================================
class PushPlusBackend(PushBackend):
    """PushPlus 后端（微信服务号推送，直接调用 HTTP 接口）"""

    name = "PushPlus"

    def __init__(self, token: str):
        self.token = token

    def _render(self, payload: dict) -> str:
        # PushPlus 纯文本模板按 \n 换行
        return render_payload(payload, "\n")

    def send(self, title: str, payload: dict) -> bool:
        body = {
            "token": self.token,
            "title": title,
            "content": self._render(payload),
            "template": "txt",
        }
        try:
            resp = requests.post(PUSHPLUS_API, json=body, timeout=(10, 20))
            data = resp.json()
        except requests.exceptions.RequestException as e:
            logger.error(f"{LogEmoji.ERROR} [{self.name}] 推送失败: 网络错误 {e}")
            return False
        except ValueError:
            logger.error(f"{LogEmoji.ERROR} [{self.name}] 推送失败: 响应非 JSON（HTTP {resp.status_code}）{(resp.text or '')[:200]}")
            return False
        # PushPlus 成功返回 code=200
        if data.get("code") == 200:
            return True
        logger.error(f"{LogEmoji.ERROR} [{self.name}] 推送失败: 接口返回 {data}")
        return False


_original_init = PushService.__init__


def _patched_init(self, config):
    """先执行原注册逻辑（PushDeer / Server酱），再追加 PushPlus。"""
    _original_init(self, config)

    token = (getattr(config, "pushplus_token", "") or os.environ.get(ENV_PUSHPLUS_TOKEN, "")).strip()
    if token:
        self.backends.append(PushPlusBackend(token))
    else:
        logger.warning(f"{LogEmoji.WARNING} 环境变量 '{ENV_PUSHPLUS_TOKEN}' 未设置，跳过 PushPlus 推送。")


PushService.__init__ = _patched_init


# ============================================================================
# 补丁 2：GLaDOS 签到 challenge 适配
# ============================================================================
def _auth_headers(api, cookies: str, user_agent: str) -> dict:
    headers = dict(api.headers)
    if user_agent:
        headers["user-agent"] = user_agent
    headers["cookie"] = cookies
    return headers


def _fetch_challenge_nonce(api, cookies: str, user_agent: str):
    """GET /api/user/checkin/challenge 取 nonce；取不到返回 None（调用方回退旧协议）。"""
    url = api._get_full_url(CHALLENGE_PATH)
    try:
        resp = api.session.get(url, headers=_auth_headers(api, cookies, user_agent), timeout=(30, 60))
    except requests.exceptions.RequestException as e:
        logger.warning(f"{LogEmoji.WARNING} 获取签到 challenge 网络异常，回退旧协议: {e}")
        return None

    if not resp.ok:
        logger.warning(f"{LogEmoji.WARNING} 获取签到 challenge 失败（状态码 {resp.status_code}），回退旧协议: {(resp.text or '')[:200]}")
        return None

    try:
        data = resp.json()
    except ValueError:
        logger.warning(f"{LogEmoji.WARNING} 签到 challenge 响应非 JSON，回退旧协议: {(resp.text or '')[:200]}")
        return None

    if not isinstance(data, dict) or data.get("code") != 0:
        logger.warning(f"{LogEmoji.WARNING} 签到 challenge 响应异常，回退旧协议: {str(data)[:200]}")
        return None

    turnstile = data.get("turnstile") or data.get("turnstileSitekey") or data.get("sitekey")
    if turnstile:
        logger.warning(
            f"{LogEmoji.WARNING} 签到 challenge 要求 Cloudflare Turnstile 验证；纯 HTTP 无法完成，"
            f"仍按 challenge 尝试提交（若服务端拒绝需改用浏览器扩展）"
        )

    nonce = data.get("nonce")
    if not nonce:
        logger.warning(f"{LogEmoji.WARNING} 签到 challenge 缺少 nonce，回退旧协议")
        return None

    logger.info(f"{LogEmoji.INFO} 已获取签到 challenge，等待 {CHALLENGE_DELAY_SECONDS}s 后提交 proof")
    time.sleep(CHALLENGE_DELAY_SECONDS)
    return str(nonce)


def _post_checkin_json(api, url: str, payload: dict, cookies: str, user_agent: str):
    """以 JSON 提交签到（带 nonce/proof）。失败返回 None，由 _parse_checkin 记失败。"""
    try:
        resp = api.session.post(url, headers=_auth_headers(api, cookies, user_agent), json=payload, timeout=(60, 120))
    except requests.exceptions.RequestException as e:
        logger.error(f"{LogEmoji.ERROR} 提交签到(challenge)时发生网络错误: {e}")
        return None

    if not resp.ok:
        logger.warning(
            f"{LogEmoji.WARNING} 向 {url} 发起的请求失败，状态码 {resp.status_code}。响应内容: {(resp.text or '')[:300]}"
        )
        return None

    try:
        return resp.json()
    except ValueError:
        logger.error(f"{LogEmoji.ERROR} 签到响应解析失败")
        return None


def _remember_device(api, raw: dict, user_agent: str) -> None:
    """保持与原 _checkin_attempt 一致的 UA 缓存逻辑（设备不匹配自适应重试要用）。"""
    if raw.get("code") == 4 and raw.get("reason") == "device-mismatch":
        login_device = raw.get("loginDevice")
        if login_device in checkin.PLATFORM_UA:
            api._device_ua_cache[login_device] = checkin.PLATFORM_UA[login_device]
    elif raw.get("code") in (checkin.CheckinStatus.SUCCESS.value, checkin.CheckinStatus.REPEAT.value):
        api._device_ua_cache["_last"] = user_agent


_original_checkin_attempt = checkin.API._checkin_attempt


def _patched_checkin_attempt(self, url, data, cookies, user_agent):
    """先取 challenge 再 JSON 提交；取不到 challenge 回退旧协议（原 _checkin_attempt）。"""
    nonce = _fetch_challenge_nonce(self, cookies, user_agent)
    if not nonce:
        return _original_checkin_attempt(self, url, data, cookies, user_agent)

    payload = dict(data or {})
    payload["nonce"] = nonce
    payload["proof"] = hashlib.sha256(f"{nonce}.{CHALLENGE_SUFFIX}".encode()).hexdigest()
    logger.info(f"{LogEmoji.INFO} 提交签到（challenge 模式，已附带 nonce/proof）")

    raw = _post_checkin_json(self, url, payload, cookies, user_agent)
    if raw is None:
        return None
    _remember_device(self, raw, user_agent)
    return raw


checkin.API._checkin_attempt = _patched_checkin_attempt


if __name__ == "__main__":
    checkin.main()
