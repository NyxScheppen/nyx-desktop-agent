"""Exercise the built desktop and mobile frontend with an isolated Nyx host."""

import asyncio
import json
import runpy
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from playwright.async_api import Page, async_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.enums import TickType  # noqa: E402
from nyx.policy import policy  # noqa: E402
from nyx.timezone import USER_TIMEZONE  # noqa: E402

CONTINUITY = runpy.run_path(
    str(Path(__file__).with_name("nyx-p5-companion-continuity-e2e.py"))
)
SUPPORT = CONTINUITY["support"]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def simulate(page: Page, url: str, *, mobile: bool) -> None:
    await page.goto(url + ("/mobile" if mobile else "/"), wait_until="commit")
    if mobile:
        await page.get_by_role("button", name="打开侧栏").click()
        await page.get_by_role("dialog").get_by_role("button", name="陪伴模拟").click()
    else:
        await page.get_by_role("button", name="陪伴模拟", exact=True).click()
    simulation = page.locator("article.companion-simulation")
    await simulation.get_by_role("heading", name="第一次约定").wait_for()
    await simulation.get_by_role("button", name="下一步").click()
    await simulation.get_by_role("heading", name="想起并更正").wait_for()
    await simulation.get_by_role("button", name="回滚与分支", exact=False).click()
    await simulation.get_by_text("主线最喜欢喝茶").wait_for()
    await simulation.get_by_role("button", name="回滚分支").click()
    await simulation.get_by_text("分支最喜欢喝可可").wait_for()
    await simulation.get_by_text("保留的对话", exact=True).click()
    retained = simulation.locator("details")
    await retained.get_by_text("咖啡。", exact=True).wait_for()
    assert await retained.get_by_text("茶叶风铃", exact=False).count() == 0
    await simulation.get_by_role("button", name="重新回放").click()
    await simulation.get_by_role("heading", name="第一次约定").wait_for()


async def branch_chat(page: Page) -> None:
    await page.get_by_role("button", name="聊天", exact=True).click()
    await page.get_by_role("button", name="对话分支", exact=True).click()
    pane = page.get_by_role("region", name="对话分支")
    await pane.get_by_text("茶叶风铃", exact=False).wait_for()
    await pane.locator("article").filter(has_text="白鹭书店").get_by_role(
        "button", name="从这一轮另开分支",
    ).click()
    await pane.get_by_role("textbox", name="在这条分支继续聊").fill(CONTINUITY["QUERY"])
    await pane.get_by_role("button", name="发送", exact=True).click()
    await pane.get_by_text("咖啡", exact=True).wait_for()
    assert await pane.get_by_text("茶叶风铃", exact=False).count() == 0
    await pane.get_by_role("combobox", name="对话分支").select_option("")
    await pane.get_by_text("茶叶风铃", exact=False).wait_for()


async def personal_plans(desktop: Page, mobile: Page, app) -> None:
    mobile_chat = policy("frontend", "copy.Mobile.chat", str)
    async def mobile_view(name: str) -> None:
        await mobile.get_by_role("button", name="打开侧栏").click()
        await mobile.get_by_role("dialog").get_by_role("button", name=name).click()

    title = "手机版录入的面试练习"
    now = datetime.now(USER_TIMEZONE)
    grace = policy("initiative", "plans.event_grace_minutes", int)
    start = now - timedelta(minutes=grace + 2)
    end = now + timedelta(hours=1)
    await mobile_view("日程与计划")
    await mobile.get_by_role("button", name="新增日程").click()
    await mobile.get_by_label("事项").fill(title)
    await mobile.get_by_label("开始时间").fill(start.replace(tzinfo=None).isoformat(timespec="minutes"))
    await mobile.get_by_label("结束时间").fill(end.replace(tzinfo=None).isoformat(timespec="minutes"))
    await mobile.get_by_label("开始后还没完成时提醒我").check()
    await mobile.get_by_role("button", name="保存", exact=True).click()
    await mobile.get_by_text(title, exact=True).wait_for()

    await desktop.get_by_role("button", name="日程与计划", exact=True).click()
    await desktop.get_by_text(title, exact=True).wait_for()
    await desktop.get_by_role("button", name="目标", exact=True).click()
    await desktop.get_by_role("button", name="新增目标").click()
    await desktop.get_by_label("目标名称").fill("准备作品集")
    await desktop.get_by_label("目标周期").select_option("long_goal")
    await desktop.get_by_label("最新进展").fill("已经完成首页")
    await desktop.get_by_role("button", name="保存", exact=True).click()
    await desktop.get_by_text("准备作品集", exact=True).wait_for()

    await mobile_view(mobile_chat)
    await mobile_view("日程与计划")
    await mobile.get_by_role("button", name="目标", exact=True).click()
    goal = mobile.locator("li").filter(has_text="准备作品集")
    await goal.get_by_text("已经完成首页", exact=True).wait_for()
    await goal.get_by_role("button", name="标记完成").click()
    await goal.get_by_text("已完成", exact=True).wait_for()
    await mobile_view(mobile_chat)
    await CONTINUITY["tick"](
        app, TickType.SCHEDULED_INTERACTION_CHECK,
        "expression.scheduled_interaction_check",
    )
    await mobile.get_by_text("计划催促", exact=True).wait_for()
    await mobile.reload(wait_until="commit")
    await mobile.get_by_text("计划催促", exact=True).wait_for()
    assert await mobile.get_by_text("计划催促", exact=True).count() == 1
    assert await mobile.get_by_text(title, exact=False).count() == 1


async def main() -> None:
    frontend = ROOT / "frontend"
    vite = frontend / "node_modules" / "vite" / "bin" / "vite.js"
    if not vite.is_file() or not (frontend / "dist" / "index.html").is_file():
        raise RuntimeError("Run npm ci and npm run build in frontend first")
    backend_port, frontend_port = free_port(), free_port()
    url = f"http://localhost:{frontend_port}"

    def local_ports(system, key, typ):
        if system == "runtime" and key == "main._LOCAL_PORT":
            return backend_port
        if system == "runtime" and key == "desktop.frontend_port":
            return frontend_port
        return policy(system, key, typ)

    with (
        tempfile.TemporaryDirectory(prefix="nyx-browser-") as directory,
        patch("nyx.api.routes.policy", local_ports),
    ):
        model = CONTINUITY["Model"](None)
        async with SUPPORT["fixture"](
            Path(directory), model, fast=True, port=backend_port,
        ) as (app, client, _):
            client.headers["Host"] = f"127.0.0.1:{backend_port}"
            async with SUPPORT["stream"](client) as queue:
                for key in ("INITIAL", "CORRECTION"):
                    await CONTINUITY["main_chat"](app, client, queue, CONTINUITY[key])
            preview_config = Path(directory) / "vite-preview.mjs"
            preview_config.write_text("export default " + json.dumps({
                "preview": {"proxy": {"/api": {
                    "target": f"http://127.0.0.1:{backend_port}", "changeOrigin": True,
                }}},
            }), encoding="utf-8")
            preview = subprocess.Popen(
                [
                    "node", str(vite), "preview", "--host", "127.0.0.1",
                    "--port", str(frontend_port), "--strictPort",
                    "--config", str(preview_config),
                ],
                cwd=frontend,
            )
            try:
                async with httpx.AsyncClient(trust_env=False) as probe:
                    async def ready() -> bool:
                        if preview.poll() is not None:
                            raise RuntimeError("Vite preview exited before readiness")
                        try:
                            return (await probe.get(url)).status_code == 200
                        except httpx.ConnectError:
                            return False

                    await SUPPORT["until"](ready)
                async with async_playwright() as playwright:
                    browser = await playwright.chromium.launch(
                        channel="msedge" if sys.platform == "win32" else None,
                    )
                    try:
                        desktop = await browser.new_page(viewport={
                            "width": 1360, "height": 860,
                        })
                        await simulate(desktop, url, mobile=False)
                        await branch_chat(desktop)
                        mobile = await browser.new_page(viewport={
                            "width": 390, "height": 844,
                        })
                        await simulate(mobile, url, mobile=True)
                        await personal_plans(desktop, mobile, app)
                    finally:
                        await browser.close()
            finally:
                preview.terminate()
                try:
                    preview.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    preview.kill()
                    preview.wait()
    print("PASS: branch chat, companion simulation and desktop/mobile personal plans")


if __name__ == "__main__":
    asyncio.run(main())
