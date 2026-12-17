# -*- coding: utf-8 -*-
"""人工解题登录会话：远程浏览器截图/控制 over Redis。

由 worker 以 `python3 -m app.manual_login` 作为 manual_verify 任务子进程运行，
也兼容旧的 scripts/manual_login_session.py 转发入口。用户在 web 的
/manual-login/{session_id} 页面上完成 Epic 登录与验证码，点「完成并保存」
且检测到已登录后，本进程打印 MANUAL_LOGIN_RESULT:success 并以 0 退出，
worker 随后把 pending 凭据自动入库。取消/过期分别打印 cancelled/expired，
退出码 3/2，worker 对 manual 模式绝不自动重试。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote, urlparse

# app/ 内的模块（settings 等）按 deploy.py 的约定以 app 目录为顶层导入，
# worker 以 `python3 -m app.manual_login` 从 /app 启动时需把 app 目录补进路径。
sys.path.insert(0, str(Path(__file__).resolve().parent))

import redis
from browserforge.fingerprints import Screen
from camoufox.async_api import AsyncCamoufox

from settings import settings

# 与 app/services/epic_games_service.py 的 URL_LOGIN 保持一致；
# 不直接 import services，避免把领取/解题整套依赖拖进人工会话进程。
URL_LOGIN = (
    "https://www.epicgames.com/id/login?lang=zh-CN&noHostRedirect=true"
    "&redirectUrl=https://store.epicgames.com/zh-CN/free-games"
)

SESSION_ID = os.getenv("MANUAL_LOGIN_SESSION_ID", "")
EMAIL = os.getenv("EPIC_EMAIL", "")
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
# 默认 1200 秒：worker 子进程超时为 TTL+180、心跳 stall 预算为
# TASK_TIMEOUT_SECONDS(900)+600，TTL 太长会先撞 stall 被判卡死。
SESSION_TTL_SECONDS = int(os.getenv("MANUAL_LOGIN_TTL_SECONDS", "1200"))
SCREENSHOT_INTERVAL_SECONDS = float(os.getenv("MANUAL_LOGIN_SCREENSHOT_INTERVAL", "0.8"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DB_PATH = os.getenv("DB_PATH", str(DATA_DIR / "kiosk.db"))
SESSION_DIR = DATA_DIR / "manual_login"

r = redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)


def key(name: str) -> str:
    return f"manual_login:{name}:{SESSION_ID}"


def set_status(status: str, msg: str, **extra) -> None:
    payload = {
        "status": status,
        "msg": msg,
        "email": EMAIL,
        "session_id": SESSION_ID,
        "updated_at": int(time.time()),
        **extra,
    }
    # 状态/owner 的 Redis TTL 比会话本身多留 600 秒，用户点完「完成」后
    # 页面还能读到最终结果，而不是立刻 404。
    r.setex(key("status"), SESSION_TTL_SECONDS + 600, json.dumps(payload, ensure_ascii=False))
    r.setex(f"manual_login:owner:{SESSION_ID}", SESSION_TTL_SECONDS + 600, EMAIL)


def proxy_config() -> dict | None:
    value = os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY")
    if not value:
        return None
    parsed = urlparse(value)
    config = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        # 代理账号密码可能含百分号编码的特殊字符，urlparse 不会自动解码。
        config["username"] = unquote(parsed.username)
    if parsed.password:
        config["password"] = unquote(parsed.password)
    return config


def read_password() -> str:
    # worker 已通过 env 传入本次提交的密码（新账号还在 pending 里，
    # accounts 表读不到），优先用它；旧的手工会话场景再回退读 accounts。
    env_password = os.getenv("EPIC_PASSWORD", "")
    if env_password:
        return env_password
    try:
        from app.secure_store import CredentialCipher, connect

        with connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT credential_ciphertext FROM accounts WHERE email=?", (EMAIL,)
            ).fetchone()
        if row and row["credential_ciphertext"]:
            return CredentialCipher.from_environment().decrypt(row["credential_ciphertext"])
    except Exception as exc:
        print(f"manual login: password unavailable type={type(exc).__name__}", flush=True)
    return ""


async def is_logged_in(page) -> bool:
    with suppress(Exception):
        status = await page.locator("//egs-navigation").get_attribute("isloggedin", timeout=2000)
        if str(status).lower() == "true":
            return True
    with suppress(Exception):
        url = (page.url or "").lower()
        if "epicgames.com/id/login" not in url and "account/personal" in url:
            return True
    return False


_last_mouse = {"x": 640.0, "y": 360.0}


async def _human_click(page, x: float, y: float) -> None:
    """模拟真人点击：分步移动轨迹 + 按压停留。

    坐标瞬移+瞬间按下会被 Cloudflare Turnstile 判定为机器人，
    勾选框点了没反应（2026-12-17 实测）。
    """
    import random

    start_x, start_y = _last_mouse["x"], _last_mouse["y"]
    steps = random.randint(12, 24)
    for i in range(1, steps + 1):
        t = i / steps
        # ease-out + 轻微弧线偏移，避免直线匀速
        ease = 1 - (1 - t) ** 2
        arc = random.uniform(-6, 6) * (1 - abs(t - 0.5) * 2)
        await page.mouse.move(
            start_x + (x - start_x) * ease + arc,
            start_y + (y - start_y) * ease + arc * 0.6,
        )
        await asyncio.sleep(random.uniform(0.008, 0.025))
    await page.mouse.move(x, y)
    await asyncio.sleep(random.uniform(0.05, 0.15))
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.06, 0.14))
    await page.mouse.up()
    _last_mouse["x"], _last_mouse["y"] = x, y


async def apply_command(page, command: dict) -> str | None:
    """执行一条控制命令；返回 'success'/'cancelled' 表示会话结束。"""
    kind = command.get("type")
    if kind == "move":
        # 实时鼠标流：用户在远程画面上的真实移动轨迹原样传进来，
        # Turnstile 看到的是真人手部轨迹而非合成点击。
        x, y = float(command.get("x", 0)), float(command.get("y", 0))
        await page.mouse.move(x, y)
        _last_mouse["x"], _last_mouse["y"] = x, y
    elif kind == "down":
        x, y = float(command.get("x", 0)), float(command.get("y", 0))
        await page.mouse.move(x, y)
        await page.mouse.down()
        _last_mouse["x"], _last_mouse["y"] = x, y
    elif kind == "up":
        x, y = float(command.get("x", 0)), float(command.get("y", 0))
        await page.mouse.move(x, y)
        await page.mouse.up()
        _last_mouse["x"], _last_mouse["y"] = x, y
    elif kind == "click":
        await _human_click(page, float(command.get("x", 0)), float(command.get("y", 0)))
    elif kind == "drag":
        await page.mouse.move(float(command.get("x", 0)), float(command.get("y", 0)))
        await page.mouse.down()
        await page.mouse.move(
            float(command.get("x2", 0)),
            float(command.get("y2", 0)),
            steps=int(command.get("steps", 20)),
        )
        await page.mouse.up()
    elif kind == "type":
        text = str(command.get("text", ""))
        if text:
            await page.keyboard.type(text, delay=25)
    elif kind == "press":
        await page.keyboard.press(str(command.get("key", "Enter")))
    elif kind == "reload":
        await page.reload(wait_until="domcontentloaded")
    elif kind == "fill":
        selector = str(command.get("selector", ""))
        value = str(command.get("text", ""))
        if selector:
            await page.locator(selector).first.fill(value)
    elif kind == "goto":
        url = str(command.get("url", URL_LOGIN))
        if url.startswith("https://"):
            await page.goto(url, wait_until="domcontentloaded")
    elif kind == "finish":
        if await is_logged_in(page):
            set_status("success", "✅ 登录成功，账号已自动入库，可以关闭本页", url=page.url)
            return "success"
        set_status("waiting", "浏览器还没有检测到已登录，请先完成 Epic 登录")
    elif kind == "cancel":
        set_status("cancelled", "已取消本次人工登录")
        return "cancelled"
    return None


async def main() -> int:
    if not SESSION_ID or not EMAIL:
        print("MANUAL_LOGIN_RESULT:failed", flush=True)
        raise SystemExit("MANUAL_LOGIN_SESSION_ID and EPIC_EMAIL are required")

    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = SESSION_DIR / f"{SESSION_ID}.jpg"
    password = read_password()
    set_status("starting", "正在启动远程登录浏览器...")

    # 人工会话给真人看：强制中文界面，不用 geoip 按出口 IP 对齐语言
    # （出口在日本时页面变日文，用户没法操作）。时区/语言与出口不一致
    # 对自动解题是减分项，但人工点选时真人行为本身就是最强信号。
    result = "expired"
    async with AsyncCamoufox(
        persistent_context=True,
        user_data_dir=settings.user_data_dir,
        screen=Screen(max_width=1920, max_height=1080, min_height=1080, min_width=1920),
        humanize=True,
        headless=True,
        proxy=proxy_config(),
        geoip=False,
        locale="zh-CN",
    ) as browser:
        page = browser.pages[0] if browser.pages else await browser.new_page()
        await page.set_viewport_size({"width": 1280, "height": 720})
        await page.goto(URL_LOGIN, wait_until="domcontentloaded", timeout=60000)
        set_status("waiting", "请在画面中完成 Epic 登录和验证码", url=page.url)

        deadline = time.time() + SESSION_TTL_SECONDS
        last_shot = 0.0
        filled_email = False
        filled_password = False
        while time.time() < deadline:
            while True:
                raw = r.lpop(key("control"))
                if not raw:
                    break
                try:
                    command = json.loads(raw)
                    # 移动流积压时丢弃过期移动点，只保留最新轨迹，避免延迟滚雪球。
                    if command.get("type") == "move" and r.llen(key("control")) > 30:
                        continue
                    outcome = await apply_command(page, command)
                    if outcome:
                        result = outcome
                        break
                    if command.get("type") in {"reload", "goto"}:
                        filled_email = False
                        filled_password = False
                except Exception as exc:
                    set_status("waiting", f"操作失败: {type(exc).__name__}", url=page.url)
            if result != "expired":
                break

            # Best-effort prefill; the human can still edit both fields in the picture.
            if not filled_email:
                with suppress(Exception):
                    email_input = page.locator("#email").first
                    if await email_input.count() and await email_input.is_visible(timeout=300):
                        if not await email_input.input_value():
                            await email_input.fill(EMAIL)
                        filled_email = True
                        set_status("waiting", "邮箱已填入，请完成页面上的验证码", url=page.url)
            if not filled_password:
                with suppress(Exception):
                    password_input = page.locator("#password").first
                    if await password_input.count() and await password_input.is_visible(timeout=300):
                        if password:
                            await password_input.fill(password)
                        filled_password = True
                        set_status("waiting", "密码已填入，请完成页面上的验证码", url=page.url)

            now = time.time()
            if now - last_shot >= SCREENSHOT_INTERVAL_SECONDS:
                try:
                    await page.screenshot(path=str(screenshot_path), type="jpeg", quality=75, full_page=False)
                    if await is_logged_in(page):
                        set_status("ready", "✅ 已检测到登录成功，请点击「完成并保存」", url=page.url)
                    else:
                        set_status("waiting", "请在画面中完成 Epic 登录和验证码", url=page.url)
                except Exception as exc:
                    set_status("waiting", f"截图失败: {type(exc).__name__}", url=page.url)
                last_shot = now

            await asyncio.sleep(0.2)

    if result == "expired":
        set_status("expired", "登录会话已过期，请重新发起")
    print(f"MANUAL_LOGIN_RESULT:{result}", flush=True)
    return {"success": 0, "expired": 2, "cancelled": 3}[result]


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
