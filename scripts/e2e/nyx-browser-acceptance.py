"""Exercise the built desktop and mobile frontend with an isolated Nyx host."""

import asyncio
import json
import runpy
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from ebooklib import epub
from PIL import Image
from playwright.async_api import Locator, Page, async_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.activity.store import ActivityStore  # noqa: E402
from nyx.enums import (  # noqa: E402
    ActivityStatus,
    ActivityType,
    EventType,
    InteractionKind,
    InteractionStatus,
    TickType,
)
from nyx.eval.acceptance import (  # noqa: E402
    REPORT_PATH,
    AcceptanceDriver,
    AcceptanceReport,
    write_report,
)
from nyx.events.event import internal_event, internal_text_event  # noqa: E402
from nyx.policy import policy  # noqa: E402
from nyx.timezone import USER_TIMEZONE  # noqa: E402
from nyx.types import Activity, EvalRecord, InteractionAttempt, LlmMessage  # noqa: E402

CONTINUITY = runpy.run_path(
    str(Path(__file__).with_name("nyx-p5-companion-continuity-e2e.py"))
)
SUPPORT = CONTINUITY["support"]
SANDBOX = runpy.run_path(str(Path(__file__).with_name("nyx-p5-sandbox-e2e.py")))
ACTUAL_EVAL_CALL = "browser-actual-eval"
ACTUAL_EVAL_PROMPT = "仅正式运行可见的评估提示词"


class BrowserModel(CONTINUITY["Model"]):
    pause_revision: asyncio.Event | None = None

    async def complete(self, messages, **kwargs):
        output = await super().complete(messages, **kwargs)
        kind = kwargs["output_type"]
        if kind == "source_digest":
            output.content = json.dumps({
                "summary": "用户作品中的虚构场景", "themes": ["灯塔"],
                "content_category": "fiction",
                "points": [{"topic": "灯塔", "content": "叙述者推开了虚构的门。"}],
            })
        elif kind == "creation_plan":
            prompt = messages[-1]["content"]
            materials = json.loads(prompt.rsplit("约束：\n", 1)[1])
            revision = "修订旧作" in prompt
            reading = next(
                item for item in materials["recent_reading"]
                if item["title"] == "我的灯塔"
            )
            assert reading["origin"] == "user"
            assert "我推开了虚构的门。" in reading["excerpt"]
            assert "works-fixture" in {
                item["id"] for item in materials["recent_nyx_works"]
            }
            output.content = json.dumps({
                "mode": "revise" if revision else "new",
                "theme": "灯塔改稿" if revision else "灯塔",
                "form": "essay",
                "outline": "推门进灯塔；发现停电；用手动摇柄重新照亮航道。",
                "development": "让守塔人亲手恢复照明。",
                "parent_id": "works-fixture" if revision else None,
                "reading_id": reading["id"],
            })
        elif kind == "creation":
            prompt = messages[-1]["content"]
            assert "让守塔人亲手恢复照明。" in prompt
            revision = '"mode": "revise"' in prompt
            if revision and self.pause_revision is not None:
                self.pause_revision.set()
                await asyncio.Future()
            if "上一稿需要解决的问题" not in prompt:
                content = (
                    "灯✨亮了！\n我走近灯塔。"
                    if not revision
                    else "灯到五点亮了。我走近灯塔。"
                )
                output.content = json.dumps({
                    "title": "换个题目的重复稿", "content": content,
                })
            else:
                output.content = json.dumps({
                    "title": "修订稿" if revision else "新作",
                    "content": (
                        "风刮断电线。守塔人借旧作里那盏灯找到手摇柄，把灯转向返航的船。"
                        if revision else
                        "我推开灯塔门，灯已经灭了。我摇动生锈的把手，替迷航的船找回入口。"
                    ),
                })
        elif kind == "creation_review":
            prompt = messages[-1]["content"]
            payload = json.loads(prompt.split("创作提交检查：\n", 1)[1])
            repeated = payload["draft"]["title"] == "换个题目的重复稿"
            output.content = json.dumps({
                "accepted": not repeated,
                "reason": "只改了亮灯时间。" if repeated else "正文有实际行动。",
                "synopsis": "" if repeated else "守塔人用手摇柄照亮航道。",
            })
        return output


async def creative_works(page: Page, app, client, model) -> None:
    store = ActivityStore(app.database)
    now = time.time()
    old = Activity("works-fixture", ActivityType.CREATION, "browser",
                   ActivityStatus.COMPLETED, {
                       "result": {"title": "尼克斯的旧作", "content": "灯🙂亮了。\n我走近灯塔。"},
                   }, now, now)
    await store.insert(old)
    await page.get_by_role("button", name="创作", exact=True).click()
    panel = page.locator(".creation-panel")
    await panel.locator('input[type="file"]').set_input_files({
        "name": "我的灯塔.md", "mimeType": "text/markdown",
        "buffer": "# 我的灯塔\n我推开了虚构的门。".encode(),
    })
    work = panel.get_by_role("listitem").filter(has_text="我的灯塔")
    await work.get_by_text("你的原创作品", exact=True).wait_for()
    plain = await client.post("/api/books", files={
        "file": ("我的随笔.txt", "我的第二篇作品。".encode(), "text/plain"),
    })
    assert plain.status_code == 201 and plain.json()["origin"] == "user"
    assert not any(kind == "source_digest" for kind, _, _ in model.calls)
    await work.get_by_role("button", name="给尼克斯看").click()

    async def read_user_work():
        for kind, _, messages in model.calls:
            if kind == "source_digest":
                source = json.loads(messages[-1]["content"])
                if source["source"]["owner"] == "user":
                    return source["source_text"]
        return None

    assert "我推开了虚构的门。" in await SUPPORT["until"](read_user_work)
    old_work = panel.get_by_role("button", name="尼克斯的旧作", exact=False)
    await old_work.click()
    body = panel.locator(".creation-record__body")
    await body.evaluate("""element => {
        const range = document.createRange();
        range.setStart(element.firstChild, 1);
        range.setEnd(element.firstChild, 3);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        element.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    }""")
    await panel.get_by_role("textbox", name="你的批注").fill("好喜欢这束光")
    await panel.get_by_role("button", name="保存批注").click()
    await panel.get_by_text("好喜欢这束光", exact=True).wait_for()
    await panel.get_by_role("button", name="← 返回书架").click()
    await old_work.click()
    await panel.get_by_text("好喜欢这束光", exact=True).wait_for()

    endpoint = "/api/creations/works-fixture/annotations"
    response = await client.get(endpoint)
    assert response.json()[0]["selected_text"] == "🙂"
    invalid = await client.post(endpoint, json={
        "selection_start": 1, "selection_end": 2, "selected_text": "🙂",
        "comment": "选区只含半个字符",
    })
    assert invalid.status_code == 422
    await app.activity.assign_creation_task("写一篇灯塔随笔")

    async def subsequent_creation_prompt():
        return next((
            messages[-1]["content"]
            for kind, _, messages in model.calls if kind == "creation"
        ), None)

    prompt = await SUPPORT["until"](subsequent_creation_prompt)
    assert '"nyx_quote": "🙂"' in prompt
    assert '"user_comment": "好喜欢这束光"' in prompt
    assert "来源为用户原创作品《我的灯塔》" in prompt
    async def completed_creation(title):
        candidates = await app.activity.get_results(activity_type=ActivityType.CREATION)
        return next(
            (item for item in candidates if item.progress["result"]["title"] == title),
            None,
        )

    async def new_creation():
        return await completed_creation("新作")

    new = await SUPPORT["until"](new_creation)
    assert new.progress["result"]["reading_source"]["origin"] == "user"
    assert Path(new.progress["result"]["path"]).read_text(encoding="utf-8") == (
        new.progress["result"]["content"]
    )
    assert len([call for call in model.calls if call[0] == "creation_review"]) == 1
    assert await completed_creation("换个题目的重复稿") is None

    model.pause_revision = asyncio.Event()
    task = await app.activity.assign_creation_task("修订旧作《尼克斯的旧作》")
    await asyncio.wait_for(model.pause_revision.wait(), timeout=10)
    active = await store.get_latest_activity_for_task(task.id)
    assert active is not None
    plan_before = active.progress["creation"]
    assert plan_before["mode"] == "revise" and plan_before["parent_id"] == old.id
    assert plan_before["outline"] and not plan_before["llm_done"]
    await app.activity.interrupt(active.id, EventType.USER_MESSAGE)
    paused = await store.get(active.id)
    assert paused is not None and paused.status is ActivityStatus.PAUSED
    model.pause_revision = None
    await app.activity.on_tick(TickType.SCHEDULE_BLOCK_START)

    async def revised_creation():
        return await completed_creation("修订稿")

    revised = await SUPPORT["until"](revised_creation)
    result = revised.progress["result"]
    assert revised.id == active.id and result["parent_id"] == old.id
    assert result["outline"] == plan_before["outline"]
    assert result["skill_version"] == plan_before["skill_version"]
    assert len([call for call in model.calls if call[0] == "creation_plan"]) == 2
    assert len([call for call in model.calls if call[0] == "creation_review"]) == 3
    assert await completed_creation("换个题目的重复稿") is None
    unchanged = await store.get(old.id)
    assert unchanged is not None and unchanged.progress == old.progress

    await panel.get_by_role("button", name="← 返回书架").click()
    await panel.get_by_role("button", name="修订稿", exact=False).click()
    await panel.get_by_text("阅读灵感《我的灯塔》", exact=True).wait_for()
    await panel.get_by_role("button", name="尼克斯的旧作", exact=True).click()
    await panel.get_by_text("好喜欢这束光", exact=True).wait_for()
    print("PASS: reading-grounded plans, duplicate rejection and revision resume")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def simulate(page: Page, url: str, *, mobile: bool) -> None:
    await page.goto(url + ("/mobile" if mobile else "/"), wait_until="commit")
    if mobile:
        await open_mobile_view(page, "评测")
    else:
        await page.get_by_role("button", name="评测", exact=True).click()
    advance = page.get_by_role("button", name="推进 1 小时")
    await advance.wait_for()
    clock = page.get_by_label("沙箱时钟（北京时间）")
    await page.wait_for_function(
        """() => {
            const clock = document.querySelector('.sandbox-clock time');
            return clock?.textContent.includes('第')
                || document.querySelector('.sandbox-feedback .error-text');
        }""",
        timeout=120_000,
    )
    before = await clock.text_content()
    assert before and "第" in before, await page.locator(
        ".sandbox-feedback",
    ).inner_text()
    await advance.click()
    await page.wait_for_function(
        "(before) => document.querySelector('.sandbox-clock time').textContent !== before",
        arg=before,
        timeout=60_000,
    )
    toggle = page.get_by_role("button", name="尼克斯的状态")
    if mobile:
        assert await toggle.get_attribute("aria-expanded") == "false"
        await toggle.click()
    await page.get_by_role("tab", name="欲望").click()
    await page.get_by_role("tabpanel", name="欲望").wait_for()
    await toggle.click()
    assert not await page.get_by_role("tab", name="欲望").is_visible()
    await toggle.click()
    assert await page.get_by_role("tab", name="欲望").get_attribute("aria-selected") == "true"
    message = f"沙箱测试消息 {mobile}"
    await page.get_by_role("textbox", name="和沙箱里的尼克斯聊聊…").fill(message)
    await page.get_by_role("region", name="陪伴沙箱").get_by_role("button", name="发送").click()
    await page.get_by_text(message, exact=True).wait_for(timeout=60_000)
    await page.get_by_text(SANDBOX["REPLY"], exact=True).last.wait_for(timeout=60_000)
    await page.get_by_role("tab", name="沙箱评估", exact=True).click()
    sandbox_eval = page.get_by_role("tabpanel", name="沙箱评估")
    await sandbox_eval.get_by_text("总 token", exact=True).wait_for()
    await sandbox_eval.locator(".eval-record").first.wait_for()
    await sandbox_eval.get_by_role("searchbox").fill(ACTUAL_EVAL_CALL)
    await sandbox_eval.get_by_text("没有匹配的调用记录", exact=True).wait_for()
    await page.get_by_role("tab", name="实际评估").click()
    actual_eval = page.get_by_role("tabpanel", name="实际评估")
    await actual_eval.get_by_text("42（prompt 31 / completion 11）").wait_for()
    await actual_eval.get_by_role("searchbox").fill(ACTUAL_EVAL_CALL)
    await actual_eval.locator(".eval-record summary").click()
    await actual_eval.get_by_text(ACTUAL_EVAL_PROMPT, exact=True).wait_for()
    await page.get_by_role("tab", name="陪伴沙箱", exact=True).click()
    await page.get_by_text(message, exact=True).wait_for()


async def open_mobile_view(page: Page, name: str) -> None:
    await page.get_by_role("button", name="打开侧栏").click()
    drawer = page.get_by_role("dialog")
    await drawer.get_by_role("button", name=name, exact=True).click()


async def research_pagination(desktop: Page, mobile: Page, app, client) -> None:
    page_size = policy("behavior", "store.defaults.research_paths_page_size", int)
    count = policy("api", "routes.parameters.api_research_runs_query_default", int) + 1
    total_pages = (count + page_size - 1) // page_size
    store = app.research.store
    now = time.time()
    oldest = {
        "id": "pagination-run-0",
        "correlation_id": "pagination-path-0",
        "origin": "desire",
        "status": "completed",
        "created_at": now - 1,
        "question": "第一个主题的早期尝试",
        "activity": {"progress": {"exploration": {"actions": [{"query": "早期证据"}]}}},
    }
    await store.save("research_run", oldest)
    for index in range(count):
        await store.save("research_run", {
            **oldest,
            "id": f"pagination-latest-{index}",
            "correlation_id": f"pagination-path-{index}",
            "created_at": now + index,
            "question": f"研究验收主题 {index}",
        })
    recent = await client.get("/api/research/runs")
    assert oldest["id"] not in {run["id"] for run in recent.json()}
    last = await client.get("/api/research/paths", params={"page": total_pages + 1})
    assert last.status_code == 200, last.text
    body = last.json()
    assert body["page"] == body["total_pages"] == total_pages, body
    assert [run["id"] for run in body["paths"][-1]["attempts"]] == [
        "pagination-latest-0", oldest["id"],
    ], body
    detail = await client.get(f"/api/research/runs/{oldest['id']}")
    assert detail.json() == oldest

    await desktop.get_by_role("button", name="研究与行为反思", exact=True).click()
    await open_mobile_view(mobile, "研究与行为反思")
    for page in (desktop, mobile):
        pager = page.get_by_role("navigation", name="页面翻页")
        previous = pager.get_by_role("button", name="上一页")
        next_page = pager.get_by_role("button", name="下一页")
        await pager.get_by_text(f"1 / {total_pages}", exact=True).wait_for()
        assert await previous.is_disabled()
        assert await page.locator(".panel-body > details").filter(
            has_text="研究验收主题",
        ).count() == page_size
        for number in range(2, total_pages + 1):
            await next_page.click()
            await pager.get_by_text(f"{number} / {total_pages}", exact=True).wait_for()
        assert await next_page.is_disabled()
        topic = page.locator(".panel-body > details").filter(has_text="研究验收主题 0")
        await topic.locator(":scope > summary").click()
        assert await topic.locator(":scope > details").count() == 2
        await topic.locator(":scope > details > summary").last.click()
        await topic.get_by_text("选题、查询、追问与执行原文", exact=True).last.click()
        await topic.get_by_text("早期证据", exact=False).last.wait_for()

    await store.save("research_run", {**oldest, "status": "failed"})
    await app.bus.publish(internal_event(
        EventType.RESEARCH_PROGRESS, {"run_id": oldest["id"]}, oldest["correlation_id"],
    ))
    for page in (desktop, mobile):
        pager = page.get_by_role("navigation", name="页面翻页")
        topic = page.locator(".panel-body > details").filter(has_text="研究验收主题 0")
        await expect(topic.locator(":scope > details > summary").last).to_contain_text(
            "失败",
        )
        await pager.get_by_text(f"{total_pages} / {total_pages}", exact=True).wait_for()
        await pager.get_by_role("button", name="上一页").click()
        previous_page = f"{total_pages - 1} / {total_pages}"
        await pager.get_by_text(previous_page, exact=True).wait_for()
    print("PASS: desktop and mobile research pagination, old attempts and live refresh")


async def singleton_settings(desktop: Page, mobile: Page) -> None:
    await desktop.get_by_role("button", name="设置", exact=True).click()
    await open_mobile_view(mobile, "设置")
    for page in (desktop, mobile):
        await page.get_by_role("article", name="Nyx 的初始角色卡").wait_for()
        assert await page.get_by_role("combobox", name="当前角色").count() == 0
        assert await page.get_by_role("button", name="新建角色").count() == 0
        assert await page.get_by_role("button", name="导入角色卡").count() == 0


async def branch_chat(
    page: Page, *, mobile: bool, existing: str | None = None,
) -> str:
    if mobile:
        await open_mobile_view(page, policy("frontend", "copy.Mobile.chat", str))
    else:
        await page.get_by_role("button", name="聊天", exact=True).click()
    pane = page.locator(".nyx-mobile__chat" if mobile else ".conversation-column")
    timeline = pane.get_by_role("combobox", name="对话分支")
    tools = pane.locator(".chat-input__tools")
    await tools.get_by_role("combobox", name="讨论模式").wait_for()
    await timeline.wait_for()
    await pane.get_by_text("茶叶风铃", exact=False).wait_for()
    if existing is not None:
        await timeline.select_option(existing)
        await pane.get_by_text("咖啡", exact=True).wait_for()
        assert await pane.get_by_text("茶叶风铃", exact=False).count() == 0
        await timeline.select_option("")
    await pane.get_by_text("茶叶风铃", exact=False).wait_for()
    await pane.get_by_role("button", name="从此处分支").first.click()
    dialog = page.get_by_role("dialog", name="给新分支命名")
    name = "手机共读" if mobile else "桌面共读"
    await dialog.get_by_role("textbox", name="分支名称").fill(name)
    await dialog.get_by_role("button", name="创建并切换分支").click()
    await pane.get_by_role("textbox", name="在这条分支继续聊").fill(CONTINUITY["QUERY"])
    await pane.get_by_role("button", name="发送", exact=True).click()
    await pane.get_by_text("咖啡", exact=True).wait_for()
    assert await pane.get_by_text("茶叶风铃", exact=False).count() == 0
    branch = await timeline.input_value()
    assert branch and branch != existing
    assert await timeline.locator("option:checked").text_content() == name
    await annotate_speech(page, pane)
    await timeline.select_option("")
    await pane.get_by_text("茶叶风铃", exact=False).wait_for()
    assert await pane.get_by_text("这是一条分支批注。", exact=True).count() == 0
    await timeline.select_option(branch)
    await pane.get_by_text("这是一条分支批注。", exact=True).wait_for()
    await timeline.select_option("")

    await pane.get_by_role("button", name="修改我的消息").first.click()
    edit = page.get_by_role("dialog", name="修改这轮消息")
    revised = "这次改到周六共读。"
    await edit.get_by_role("textbox", name="修改我的消息").fill(revised)
    await edit.get_by_role("button", name="修改并发送到新分支").click()
    await edit.wait_for(state="hidden")
    history = pane.locator(".message-list")
    await history.get_by_text(revised, exact=True).wait_for()
    assert await history.get_by_text(CONTINUITY["CORRECTION"], exact=True).count() == 0
    await timeline.select_option("")
    await pane.get_by_text("茶叶风铃", exact=False).wait_for()
    return branch


async def annotate_speech(page: Page, pane: Locator) -> None:
    await page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    speech = pane.locator("[data-speak-id]").filter(has_text="咖啡").last
    await speech.click()
    menu = pane.get_by_role("group", name="选中文字的操作")
    editor = pane.get_by_role("textbox", name="对回复的批注")
    assert await menu.count() == 0 and await editor.count() == 0
    select = """(node) => {
        const selection = window.getSelection();
        selection.setBaseAndExtent(node.firstChild, 0, node.firstChild, 1);
    }"""
    await speech.evaluate(select)
    await menu.get_by_role("button", name="复制", exact=True).click()
    assert await page.evaluate("navigator.clipboard.readText()") == "咖"
    await speech.evaluate(select)
    await menu.get_by_role("button", name="批注", exact=True).click()
    quote = pane.locator(".chat-input__annotation blockquote")
    await quote.get_by_text("咖", exact=True).wait_for()
    await editor.fill("这是一条分支批注。")
    await pane.get_by_role("button", name="发送批注").click()
    await pane.get_by_text("这是一条分支批注。", exact=True).wait_for()


async def test_results(desktop: Page, mobile: Page, path: Path) -> None:
    await desktop.get_by_role("button", name="评测", exact=True).click()
    await open_mobile_view(mobile, "评测")
    for page in (desktop, mobile):
        await page.get_by_role("tab", name="测试结果").click()
    for page in (desktop, mobile):
        await page.get_by_text("当前宿主还没有可查看的验收报告。").wait_for()

    now = datetime.now(UTC)
    write_report(path, AcceptanceReport(started_at=now, finished_at=now, drivers=[
        AcceptanceDriver(
            name="nyx-p5-companion-continuity-e2e", status="passed", duration_ms=1234,
        ),
        AcceptanceDriver(
            name="nyx-browser-acceptance", status="timed_out", duration_ms=1000,
        ),
        AcceptanceDriver(name="nyx-p5-conversation-e2e", status="not_run"),
    ]))
    for page in (desktop, mobile):
        await page.get_by_role("button", name="刷新结果").click()
        await page.get_by_role("heading", name="测试结果").wait_for()
        report = page.locator("article.test-results")
        for name, status in (
            ("nyx-p5-companion-continuity-e2e", "通过"),
            ("nyx-browser-acceptance", "超时"),
            ("nyx-p5-conversation-e2e", "未执行"),
        ):
            row = report.get_by_role("row").filter(has_text=name)
            await row.get_by_role("cell", name=status, exact=True).wait_for()
        assert await report.locator("time").count() == 2
        assert await report.evaluate(
            "(panel) => panel.scrollWidth <= panel.clientWidth",
        )


async def reply_disposition(desktop: Page, mobile: Page, app, model) -> None:
    note = "院子里的风铃响了，记一下就好。"
    question = "以前你会给树取名字吗？"
    model.reply_decisions.update({
        (note, False): "recorded",
        (question, False): "deferred",
    })
    reply = "统一回复，保留已确认的工具执行事实。"
    waiting = desktop.get_by_text(policy("frontend", "copy.ChatInput.small", str), exact=True)
    desktop_chat = desktop.locator(".chat-input__field")
    mobile_chat = mobile.locator(".chat-input__field")
    previous_replies = await desktop.get_by_text(reply, exact=True).count()

    model.pause, model.entered = "reply_disposition", asyncio.Event()
    await desktop_chat.fill(note)
    await desktop_chat.press("Enter")
    try:
        await waiting.wait_for()
        await mobile.get_by_text(note, exact=True).wait_for()
    finally:
        model.release.set()
    await waiting.wait_for(state="hidden")
    assert await desktop.get_by_text(reply, exact=True).count() == previous_replies

    await mobile_chat.fill(question)
    await mobile_chat.press("Enter")
    await desktop.get_by_text(question, exact=True).wait_for()

    async def recorded():
        latest = await app.bus.list_events(event_type=EventType.REPLY_DISPOSITION, limit=1)
        return (
            latest and latest[0].content["decision"] == "deferred"
            and await app.bus.has_effect(latest[0].correlation_id, "expression.user_message")
        )
    await SUPPORT["until"](recorded)
    await waiting.wait_for(state="hidden")
    await mobile.reload(wait_until="commit")
    await mobile.get_by_text(question, exact=True).wait_for()
    assert await desktop.get_by_text(reply, exact=True).count() == previous_replies

    get_state = app.inner_life.get_state

    async def energized():
        return replace(await get_state(), energy=85)
    with patch.object(app.inner_life, "get_state", energized):
        await SUPPORT["reconsider"](app)
    for page in (desktop, mobile):
        await page.get_by_text(reply, exact=True).nth(previous_replies).wait_for()
        assert await page.get_by_text(question, exact=True).count() == 1


async def late_question_reply(desktop: Page, mobile: Page, app) -> None:
    question = "你小时候最喜欢哪本绘本？"
    statement = "我想起了几本童年绘本。"
    now = time.time()
    store = app.expression._interaction_store
    for identity, text, status in (
        ("old-question", question, InteractionStatus.EXPIRED),
        ("old-statement", statement, InteractionStatus.WAITING),
    ):
        event = internal_text_event(EventType.INITIATE_CHAT, text, identity)
        event.timestamp = now - 86400
        deadline = now - 84600 if status is InteractionStatus.EXPIRED else now + 1800
        await store.create(InteractionAttempt(
            id=identity, kind=InteractionKind.INITIATE_CHAT, source_id=identity,
            correlation_id=identity, text=text, created_at=now - 86400,
            expires_at=deadline, status=status,
        ))
        event.content.update(attempt_id=identity, expires_at=deadline)
        await app.bus.publish(event)
    await desktop.reload(wait_until="commit")
    await desktop.get_by_role("button", name="聊天", exact=True).click()
    await mobile.reload(wait_until="commit")
    await open_mobile_view(mobile, policy("frontend", "copy.Mobile.chat", str))
    copy = policy("frontend", "copy.MessageBubble.reply_to_question", str)
    cancel = policy("frontend", "copy.ChatInput.cancel_reply_target", str)
    for page in (desktop, mobile):
        bubble = page.locator(".message-bubble").filter(has_text=question)
        action = bubble.get_by_role("button", name=copy)
        await action.click()
        field = page.locator(".chat-input__field")
        assert await field.evaluate("(field) => field === document.activeElement")
        cancel_action = page.get_by_role("button", name=cancel)
        await cancel_action.wait_for()
        await cancel_action.click()
        await cancel_action.wait_for(state="hidden")
        plain = page.locator(".message-bubble").filter(has_text=statement)
        await plain.get_by_text(statement, exact=True).wait_for()
        assert await plain.get_by_role("button", name=copy).count() == 0
        await plain.get_by_text(statement, exact=True).click()
        assert await cancel_action.count() == 0
    await mobile.locator(".message-bubble").filter(has_text=question).get_by_role(
        "button", name=copy
    ).click()
    answer = "我最喜欢的是《好饿的毛毛虫》。"
    field = mobile.locator(".chat-input__field")
    await field.fill(answer)
    await field.press("Enter")

    async def attached():
        attempt = await store.get("old-question")
        return attempt.status is InteractionStatus.ANSWERED and attempt.answer_event_id

    identity = await SUPPORT["until"](attached)
    event = await app.bus.get_event(identity)
    assert event.content["reply_to"] == "old-question"
    await desktop.get_by_text(answer, exact=True).wait_for()
    print("PASS: only questions show the reply action, including expired questions")


async def research_question_answer(desktop: Page, mobile: Page, app) -> None:
    now = time.time()
    run_id = f"browser-research-answer-{uuid4()}"
    initial_question = "查《浏览器答复验收》的设定依据"
    waiting_question = "《浏览器答复验收》的设定里，作者确认了哪项细节？"
    await app.research.store.save("research_run", {
        "id": run_id,
        "origin": "desire",
        "correlation_id": run_id,
        "status": "waiting_user",
        "created_at": now,
        "question": initial_question,
        "chat_attempt_id": None,
        "activity": {
            "id": run_id,
            "type": ActivityType.FREE_EXPLORATION.value,
            "schedule_block_id": "browser",
            "status": ActivityStatus.PAUSED.value,
            "progress": {
                "intent": initial_question,
                "description": initial_question,
                "research_scope": {"interest": "作品设定", "topic": "验收"},
                "exploration": {
                    "autonomous": True,
                    "initial_question": initial_question,
                    "question": initial_question,
                    "waiting_question": waiting_question,
                    "waiting_source": "浏览器答复验收",
                    "actions": [{
                        "name": "ask_user", "text": waiting_question,
                        "status": "waiting", "ok": False,
                    }],
                    "state": "waiting_user",
                    "unresolved_questions": [initial_question],
                },
            },
            "started_at": now,
            "ended_at": None,
        },
        "skill_snapshot_raw": {},
        "result": None,
        "cancel_requested": False,
        "settled": False,
    })
    await app.expression.sync_research_questions(app.research)
    assert await app.research.store.get("research_run", run_id) is not None
    user_event_ids = {
        event.id
        for event in await app.bus.list_events(event_type=EventType.USER_MESSAGE)
    }
    answer = "作者确认她当时选择留下来守灯塔。"
    answer_label = policy(
        "frontend", "copy.MessageBubble.research_answer_label", str,
    )
    submit_label = policy(
        "frontend", "copy.MessageBubble.research_answer_submit", str,
    )
    mobile_chat = policy("frontend", "copy.Mobile.chat", str)
    for page in (desktop, mobile):
        await page.reload(wait_until="commit")
        if page is mobile:
            await open_mobile_view(page, mobile_chat)
        else:
            await page.get_by_role("button", name="聊天", exact=True).click()
        bubble = page.locator(".message-bubble--ask").filter(
            has_text=waiting_question,
        )
        await bubble.get_by_label(answer_label).wait_for()
        assert await bubble.get_by_role(
            "button",
            name=policy("frontend", "copy.MessageBubble.reply_to_question", str),
        ).count() == 0
    for page in (desktop, mobile):
        if page is mobile:
            await open_mobile_view(page, "研究与行为反思")
        else:
            await page.get_by_role("button", name="研究与行为反思", exact=True).click()
        panel_body = page.locator(".panel-body")
        await panel_body.wait_for()
        assert await panel_body.locator("input, textarea").count() == 0
        if page is mobile:
            await open_mobile_view(page, mobile_chat)
        else:
            await page.get_by_role("button", name="聊天", exact=True).click()

    desktop_bubble = desktop.locator(".message-bubble--ask").filter(
        has_text=waiting_question,
    )
    await desktop_bubble.get_by_label(answer_label).fill(answer)
    await desktop_bubble.get_by_role("button", name=submit_label).click()
    await desktop_bubble.get_by_role("status").wait_for()
    assert await desktop.locator(".message-bubble--user").filter(
        has_text=answer,
    ).count() == 0
    assert {
        event.id
        for event in await app.bus.list_events(event_type=EventType.USER_MESSAGE)
    } == user_event_ids
    record = await app.research.store.get("research_run", run_id)
    assert record is not None
    actions = record["activity"]["progress"]["exploration"]["actions"]
    assert [action["text"] for action in actions if action["name"] == "user_answer"] == [
        answer,
    ]

    await mobile.reload(wait_until="commit")
    await open_mobile_view(mobile, mobile_chat)
    mobile_bubble = mobile.locator(".message-bubble--ask").filter(
        has_text=waiting_question,
    )
    assert await mobile_bubble.locator(
        ".message-bubble__research-answer textarea"
    ).count() == 0
    print("PASS: desktop/mobile research answers stay out of ordinary chat")


async def personal_plans(desktop: Page, mobile: Page, app, model) -> None:
    mobile_chat = policy("frontend", "copy.Mobile.chat", str)
    async def mobile_view(name: str) -> None:
        await open_mobile_view(mobile, name)

    title = "手机版录入的面试练习"
    now = datetime.now(USER_TIMEZONE)
    grace = policy("initiative", "plans.event_grace_minutes", int)
    start = now - timedelta(minutes=grace + 2)
    end = now + timedelta(hours=1)

    def calendar_day(page: Page, day: datetime) -> Locator:
        name = f"{day.year}年{day.month}月{day.day}日"
        return page.get_by_role("table").get_by_role("button", name=name)

    await mobile_view("日程与计划")
    await mobile.get_by_role("button", name="上个月").click()
    await mobile.get_by_role("button", name="下个月").click()
    await mobile.get_by_role("button", name="今天", exact=True).click()
    await calendar_day(mobile, start).click()
    await mobile.get_by_role("button", name="新增日程").click()
    await mobile.get_by_label("事项").fill(title)
    await mobile.get_by_label("开始时间").fill(start.strftime("%H:%M"))
    await mobile.get_by_label("结束时间").fill(end.strftime("%H:%M"))
    default_end_date = await mobile.get_by_label("结束日期").input_value()
    assert default_end_date == start.date().isoformat()
    await mobile.get_by_label("结束日期").fill(end.date().isoformat())
    await mobile.get_by_label("开始后还没完成时提醒我").check()
    await mobile.get_by_role("button", name="保存", exact=True).click()
    await mobile.get_by_text(title, exact=True).wait_for()
    selected_day = calendar_day(mobile, start)
    assert await selected_day.get_attribute("aria-pressed") == "true"
    assert "有日程" in (await selected_day.get_attribute("aria-label") or "")
    await mobile.get_by_role("button", name="目标", exact=True).click()
    await mobile.get_by_role("button", name="新增目标").click()
    await mobile.get_by_label("目标名称").fill("准备作品集")
    await mobile.get_by_label("目标周期").select_option("long_goal")
    await mobile.get_by_label("最新进展").fill("已经完成首页")
    goal_start = now.replace(tzinfo=None).isoformat(timespec="minutes")
    await mobile.get_by_label("开始时间", exact=True).fill(goal_start)
    await mobile.get_by_role("button", name="保存", exact=True).click()
    await mobile.get_by_text("准备作品集", exact=True).wait_for()

    await desktop.get_by_role("button", name="日程与计划", exact=True).click()
    await calendar_day(desktop, start).click()
    await desktop.get_by_text(title, exact=True).wait_for()
    await desktop.get_by_role("button", name="目标", exact=True).click()
    goal = desktop.locator("li").filter(has_text="准备作品集")
    await goal.get_by_text("已经完成首页", exact=True).wait_for()
    await goal.locator(f'time[datetime="{goal_start}"]').wait_for()
    await goal.get_by_role("button", name="编辑").click()
    goal_end = (now.replace(tzinfo=None) + timedelta(days=1)).isoformat(timespec="minutes")
    await desktop.get_by_label("结束时间（可选）").fill(goal_end)
    await desktop.get_by_role("button", name="保存", exact=True).click()
    await goal.locator(f'time[datetime="{goal_end}"]').wait_for()

    await mobile.get_by_role("button", name="日程", exact=True).click()
    await mobile.get_by_role("button", name="今天", exact=True).click()
    await mobile.get_by_role("button", name="下个月").click()
    next_month = (now.replace(day=1) + timedelta(days=32)).replace(day=10)
    following_day = next_month + timedelta(days=1)
    overnight = "跨夜值班"
    await calendar_day(mobile, next_month).click()
    await mobile.get_by_role("button", name="新增日程").click()
    await mobile.get_by_label("事项").fill(overnight)
    await mobile.get_by_label("开始时间").fill("23:00")
    await mobile.get_by_label("结束时间").fill("01:00")
    await mobile.get_by_label("结束日期").fill(following_day.date().isoformat())
    await mobile.get_by_role("button", name="保存", exact=True).click()
    await mobile.get_by_text(overnight, exact=True).wait_for()
    await calendar_day(mobile, following_day).click()
    await mobile.get_by_text(overnight, exact=True).wait_for()
    await calendar_day(mobile, following_day + timedelta(days=1)).click()
    await mobile.get_by_text("这一天还没有日程。", exact=True).wait_for()
    assert await mobile.get_by_text(overnight, exact=True).count() == 0
    await calendar_day(mobile, following_day).click()
    mobile.once("dialog", lambda dialog: dialog.accept())
    overnight_item = mobile.locator("li").filter(has_text=overnight)
    await overnight_item.get_by_role("button", name="删除").click()
    await mobile.get_by_text(overnight, exact=True).wait_for(state="hidden")

    # Check the actual request sent to the model by an ordinary mobile chat.
    await mobile_view(mobile_chat)
    message = "准备作品集的时候，我可以先歇一下吗？"
    chat = mobile.locator(".chat-input__field")
    replies = mobile.get_by_text("统一回复，保留已确认的工具执行事实。", exact=True)
    before_reply = await replies.count()
    await chat.fill(message)
    await chat.press("Enter")

    async def received_prompt() -> str | None:
        for kind, _, entries in reversed(model.calls):
            if kind == "reply" and message in entries[-1]["content"]:
                return entries[0]["content"]
        return None

    prompt = await SUPPORT["until"](received_prompt)
    assert start.isoformat(timespec="minutes") in prompt
    assert end.isoformat(timespec="minutes") in prompt
    assert prompt.index(f'"title": "{title}"') < prompt.index('"title": "准备作品集"')
    await replies.nth(before_reply).wait_for()

    await chat.fill("全部的日程吧。")
    await chat.press("Enter")
    await mobile.get_by_text("匹配日程共 1 条。", exact=False).wait_for()
    await mobile.get_by_text(f"「{title}」", exact=False).wait_for()

    await mobile_view("日程与计划")
    await mobile.get_by_role("button", name="今天", exact=True).click()
    await mobile.get_by_role("button", name="下个月").click()
    month_after = (next_month.replace(day=1) + timedelta(days=32)).replace(day=1)
    repeat_start = month_after - timedelta(days=1)
    repeat_end = month_after + timedelta(days=1)
    repeated = "每天背单词"
    await calendar_day(mobile, repeat_start).click()
    await mobile.get_by_role("button", name="新增日程").click()
    await mobile.get_by_label("事项").fill(repeated)
    await mobile.get_by_label("开始时间").fill("19:00")
    await mobile.get_by_label("结束时间").fill("19:30")
    await mobile.get_by_role("combobox", name="重复", exact=True).select_option("daily")
    await mobile.get_by_label("重复至（可选，含当天）").fill(repeat_end.date().isoformat())
    await mobile.get_by_role("button", name="保存", exact=True).click()
    await mobile.get_by_text(repeated, exact=True).wait_for()
    await mobile.get_by_role("button", name="下个月").click()
    mobile_item = mobile.locator("li").filter(has_text=repeated)
    await mobile_item.get_by_role("button", name="标记完成").click()
    await mobile_item.get_by_text("已完成", exact=True).wait_for()
    await calendar_day(mobile, repeat_end).click()
    await mobile_item.get_by_role("button", name="标记完成").wait_for()
    await calendar_day(mobile, repeat_end + timedelta(days=1)).click()
    await mobile.get_by_text("这一天还没有日程。", exact=True).wait_for()

    await mobile_view(mobile_chat)
    await goal.get_by_role("button", name="标记完成").click()
    await goal.get_by_text("已完成", exact=True).wait_for()
    await desktop.get_by_role("button", name="日程", exact=True).click()
    await desktop.get_by_role("button", name="今天", exact=True).click()
    for _ in range(2):
        await desktop.get_by_role("button", name="下个月").click()
    await calendar_day(desktop, month_after).click()
    desktop_item = desktop.locator("li").filter(has_text=repeated)
    await desktop_item.get_by_text("已完成", exact=True).wait_for()
    await desktop_item.get_by_role("button", name="编辑整组").click()
    assert await desktop.get_by_label("开始日期").input_value() == repeat_start.date().isoformat()
    await desktop.get_by_role("button", name="取消", exact=True).click()
    desktop.once("dialog", lambda dialog: dialog.accept())
    await desktop_item.get_by_role("button", name="删除整组").click()
    await desktop.get_by_text("这一天还没有日程。", exact=True).wait_for()
    await mobile_view("日程与计划")
    await mobile.get_by_role("button", name="目标", exact=True).click()
    await mobile.locator("li").filter(has_text="准备作品集").get_by_text(
        "已完成", exact=True,
    ).wait_for()
    await mobile_view(mobile_chat)
    await CONTINUITY["tick"](
        app, TickType.SCHEDULED_INTERACTION_CHECK,
        "expression.scheduled_interaction_check",
    )
    await mobile.get_by_text("计划催促", exact=True).wait_for()
    await mobile.reload(wait_until="commit")
    await mobile.get_by_text("计划催促", exact=True).wait_for()
    assert await mobile.get_by_text("计划催促", exact=True).count() == 1
    assert await mobile.get_by_text(f"你安排的「{title}」", exact=False).count() == 1


async def chat_photos(desktop: Page, mobile: Page, branch: str) -> None:
    output = BytesIO()
    Image.new("RGB", (640, 512), "green").save(output, format="PNG")
    image = {"name": "fixture.png", "mimeType": "image/png", "buffer": output.getvalue()}
    await open_mobile_view(mobile, policy("frontend", "copy.Mobile.chat", str))
    chat = mobile.locator(".nyx-mobile__chat")
    timeline = chat.get_by_role("combobox", name="对话分支")
    await timeline.select_option(branch)
    await chat.get_by_role("textbox", name="在这条分支继续聊").wait_for()
    await chat.locator('input[type="file"]').set_input_files(image)
    await chat.get_by_role("img", name="照片预览").wait_for()
    await chat.get_by_role("button", name="发送", exact=True).click()
    await chat.get_by_role("img", name="聊天照片").wait_for()
    assert await chat.get_by_role("img", name="照片预览").count() == 0

    await desktop.get_by_role("button", name="照片库", exact=True).click()
    gallery = desktop.get_by_role("region", name="照片库")
    await gallery.get_by_text("这条时间线还没有照片。").wait_for()
    await gallery.get_by_role("combobox", name="时间线").select_option(branch)
    await gallery.get_by_role("button", name="照片模型观察到绿色方块。").click()
    dialog = desktop.get_by_role("dialog", name="照片预览")
    await dialog.get_by_text("尼克斯看到的内容").wait_for()
    await dialog.get_by_role("img").wait_for()
    await dialog.get_by_role("button", name="关闭照片预览").click()

    await open_mobile_view(mobile, "照片库")
    mobile_gallery = mobile.get_by_role("region", name="照片库")
    await mobile_gallery.get_by_role("combobox", name="时间线").select_option(branch)
    await mobile_gallery.get_by_role("button", name="照片模型观察到绿色方块。").wait_for()

    await open_mobile_view(mobile, policy("frontend", "copy.Mobile.chat", str))
    await chat.locator(".chat-input__field").fill("主线照片附言")
    await chat.locator('input[type="file"]').set_input_files(image)
    await chat.get_by_role("button", name="发送", exact=True).click()
    await chat.get_by_role("img", name="聊天照片").wait_for()
    await chat.get_by_text("主线照片附言", exact=True).wait_for()
    await mobile.reload()
    await chat.get_by_role("img", name="聊天照片").wait_for()
    print("PASS: mobile photo upload, main history replay and desktop/mobile galleries")


async def speech_playback(browser, url, client, directory) -> None:
    fixture = epub.EpubBook()
    fixture.set_identifier("nyx-speech-acceptance")
    fixture.set_title("朗读验收用书")
    fixture.set_language("zh-CN")
    chapters = []
    for offset, name in enumerate(("松林", "渡口")):
        chapter = epub.EpubHtml(
            title=name, file_name=f"chapter-{offset}.xhtml", lang="zh-CN",
        )
        chapter.content = f"<h1>{name}</h1><p>{name}的雨声渐渐停了。</p>"
        chapters.append(chapter)
        fixture.add_item(chapter)
    fixture.toc = tuple(chapters)
    fixture.add_item(epub.EpubNcx())
    fixture.add_item(epub.EpubNav())
    fixture.spine = chapters
    path = Path(directory) / "speech.epub"
    epub.write_epub(str(path), fixture)
    imported = await client.post(
        "/api/books", files={"file": (path.name, path.read_bytes(), "application/epub+zip")},
    )
    assert imported.status_code == 201, imported.text
    book = imported.json()
    book_id = book["id"]
    response = await client.get(
        f"/api/books/{book_id}/paragraphs", params={"from": 1, "to": book["total_paragraphs"]},
    )
    paragraphs = response.json()
    chapter_starts = [p["index"] for p in paragraphs if p["is_chapter_start"]]
    assert len(chapter_starts) == 2, paragraphs
    labels = policy("speech", "copy", dict[str, str])

    for mobile in (False, True):
        previous = (await client.get(f"/api/progress/{book_id}")).json()
        reset = await client.put(f"/api/progress/{book_id}", json={
            "user_position": 1, "nyx_position": previous["nyx_position"],
            "reading_speed": previous["reading_speed"], "expected_revision": previous["revision"],
        })
        assert reset.status_code == 200, reset.text
        page = await browser.new_page(viewport={"width": 390 if mobile else 1360, "height": 860})
        try:
            await check_system_speech(
                page, url, mobile, client, book, paragraphs, chapter_starts[1], labels,
            )
        finally:
            await page.close()
    print("PASS: system speech engines, retry, pause, resume, EPUB chapters and cancellation")


async def check_system_speech(
    page, url, mobile, client, book, paragraphs, chapter_two, labels,
) -> None:
    # Drive platform callbacks explicitly while exercising the real UI and progress API.
    await page.add_init_script(script="""
        const speech = window.testSpeech = { call: null, fail: true };
        function start(text, callback) {
            const call = { text, paused: false, finish: () => callback("done") };
            speech.call = call;
            if (speech.fail) {
                speech.fail = false;
                speech.call = null;
                callback("error");
            } else {
                callback("started");
            }
            return call;
        }
        if (location.pathname === "/mobile") {
            const emit = (id, status) =>
                dispatchEvent(new CustomEvent("nyx:speech-event", {
                    detail: { id, status },
                }));
            window.ReactNativeWebView = { postMessage(json) {
                const { type, id, text } = JSON.parse(json);
                if (type === "ready") {
                    dispatchEvent(new CustomEvent("nyx:speech-capability"));
                }
                if (type === "speech-start") {
                    queueMicrotask(() => {
                        const call = start(text, (status) => emit(id, status));
                        call.id = id;
                    });
                }
                if (type === "speech-stop" && speech.call?.id === id) {
                    speech.call = null;
                }
            } };
        } else {
            window.SpeechSynthesisUtterance = class {
                constructor(text) { this.text = text; }
            };
            const synth = new EventTarget();
            Object.assign(synth, {
                getVoices: () => [{ lang: "zh-CN", localService: true }],
                speak: (item) => start(item.text, (status) => {
                    if (status === "done") item.onend?.();
                    else if (status === "error") item.onerror?.();
                    else item.onstart?.();
                }),
                pause: () => { if (speech.call) speech.call.paused = true; },
                resume: () => { if (speech.call) speech.call.paused = false; },
                cancel: () => { speech.call = null; },
            });
            Object.defineProperty(window, "speechSynthesis", { value: synth });
        }
    """)
    synthesis_urls = []
    progress_writes = []

    def observe_request(request):
        if request.url.endswith("/speech"):
            synthesis_urls.append(request.url)
        if request.method == "PUT" and request.url.endswith(f"/progress/{book['id']}"):
            progress_writes.append(request.post_data_json)

    page.on("request", observe_request)
    await page.goto(url + ("/mobile" if mobile else "/"))
    if mobile:
        await open_mobile_view(page, policy("frontend", "copy.Mobile.chat", str))
    button = page.get_by_role("button", name=labels["play_reply"], exact=True).first
    await button.click()
    await page.get_by_text(labels["system_unavailable"], exact=True).wait_for()
    await page.get_by_role("button", name=labels["retry"], exact=True).click()
    pause = page.get_by_role("button", name=labels["pause"], exact=True)
    await pause.click()
    assert await page.evaluate("testSpeech.call === null || testSpeech.call.paused")
    await page.get_by_role("button", name=labels["resume"], exact=True).click()
    await pause.wait_for()
    await page.evaluate("testSpeech.call.finish()")
    await pause.wait_for(state="detached")
    await button.click()
    await pause.wait_for()
    await page.evaluate("testSpeech.call.finish()")
    await pause.wait_for(state="detached")

    if mobile:
        await open_mobile_view(page, "书架")
    else:
        await page.get_by_role("button", name="开始阅读", exact=True).click()
    await page.locator(".bookshelf__item").filter(has_text=book["title"]).click()
    await page.get_by_role("button", name=labels["start_reading"], exact=True).click()
    active = page.locator(".reader-text__para[aria-current=true]")
    for paragraph in paragraphs[:chapter_two]:
        await active.filter(has_text=paragraph["text"].strip()).wait_for()
        await pause.wait_for()
        assert await page.evaluate("testSpeech.call.text") == paragraph["text"].strip()
        if paragraph["index"] < chapter_two:
            await page.evaluate("testSpeech.call.finish()")

    async def at_chapter_two():
        progress = await client.get(f"/api/progress/{book['id']}")
        return progress.json()["user_position"] == chapter_two

    await SUPPORT["until"](at_chapter_two)
    await page.evaluate("() => { window.staleFinish = testSpeech.call.finish; }")
    await page.get_by_role("button", name="返回书架", exact=True).click()
    await active.wait_for(state="detached")
    assert await page.evaluate("testSpeech.call === null")
    await page.evaluate("staleFinish()")
    final_progress = await client.get(f"/api/progress/{book['id']}")
    assert final_progress.json()["user_position"] == chapter_two, (
        mobile, final_progress.json(), progress_writes,
    )
    assert not synthesis_urls, synthesis_urls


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
        ExitStack() as stack,
    ):
        stack.enter_context(patch("nyx.api.routes.VisionClient.from_config", return_value=object()))
        stack.enter_context(patch(
            "nyx.api.routes.describe_photo", return_value="照片模型观察到绿色方块。",
        ))
        model = BrowserModel(None)
        async with SUPPORT["fixture"](
            Path(directory), model, fast=True, port=backend_port,
        ) as (app, client, _):
            stack.enter_context(SANDBOX["configured_model"](app.host))
            client.headers["Host"] = f"127.0.0.1:{backend_port}"
            async with SUPPORT["stream"](client) as queue:
                for key in ("INITIAL", "CORRECTION"):
                    await CONTINUITY["main_chat"](app, client, queue, CONTINUITY[key])
            await app.eval_store.insert(
                EvalRecord(
                    id=ACTUAL_EVAL_CALL, call_id=ACTUAL_EVAL_CALL, created_at=time.time(),
                    module="expression", output_type="speak", model="host-fixture",
                    correlation_id=ACTUAL_EVAL_CALL, ooc_keyword=1.0, ooc_embed=None,
                    prompt_tokens=31, completion_tokens=11,
                ),
                [LlmMessage(role="user", content=ACTUAL_EVAL_PROMPT)],
            )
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
                        desktop_branch = await branch_chat(desktop, mobile=False)
                        mobile = await browser.new_page(viewport={
                            "width": 390, "height": 844,
                        })
                        await simulate(mobile, url, mobile=True)
                        print("PASS: separate actual and sandbox evaluation on desktop and mobile")
                        await branch_chat(mobile, mobile=True, existing=desktop_branch)
                        await reply_disposition(desktop, mobile, app, model)
                        await test_results(
                            desktop, mobile, Path(directory) / REPORT_PATH,
                        )
                        await personal_plans(desktop, mobile, app, model)
                        await singleton_settings(desktop, mobile)
                        await creative_works(desktop, app, client, model)
                        await chat_photos(desktop, mobile, desktop_branch)
                        await research_pagination(desktop, mobile, app, client)
                        await research_question_answer(desktop, mobile, app)
                        await speech_playback(browser, url, client, directory)
                        await late_question_reply(desktop, mobile, app)
                    finally:
                        await browser.close()
            finally:
                preview.terminate()
                try:
                    preview.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    preview.kill()
                    preview.wait()
    print("PASS: desktop/mobile reply decisions, branch chat, results, simulation, plans and Nyx settings")


if __name__ == "__main__":
    asyncio.run(main())
