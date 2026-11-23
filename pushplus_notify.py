"""在 checkin.py 基础上追加 PushPlus 推送后端（不修改原脚本）。

用法
----
Workflow 里把 `python checkin.py` 改为 `python pushplus_notify.py` 即可。
仓库 Secret 增加 `PUSHPLUS_TOKEN`（pushplus.plus → 一对一推送 页面的 token）。

原理
----
checkin.py 的推送层是策略模式：`PushService` 构造时按已配置的环境变量注册
`PushDeerBackend` / `ServerChanBackend`，`send()` 会向全部后端「都发」。
本脚本在运行时向 `PushService.backends` 追加一个 `PushPlusBackend`，
签到、查询、兑换、结果渲染全部仍由原脚本负责。

优点：不触碰 checkin.py，后续上游更新可直接覆盖，不会产生冲突。
"""

import os

import requests

import checkin
from checkin import LogEmoji, PushBackend, PushService, render_payload

logger = checkin.logger

ENV_PUSHPLUS_TOKEN = "PUSHPLUS_TOKEN"
PUSHPLUS_API = "https://www.pushplus.plus/send"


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


if __name__ == "__main__":
    checkin.main()
