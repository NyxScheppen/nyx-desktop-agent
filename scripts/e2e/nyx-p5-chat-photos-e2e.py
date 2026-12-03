"""Verify chat photo admission, recall, galleries and timeline isolation."""

import asyncio
import os
import runpy
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

CONTINUITY = runpy.run_path(
    str(Path(__file__).with_name("nyx-p5-companion-continuity-e2e.py"))
)
SUPPORT = CONTINUITY["support"]
API = CONTINUITY["api"]
PREFIX = CONTINUITY["PREFIX"]
QUERY = "你还记得我上次发过的照片吗？"
MAIN_OBSERVATION = "红色风车"
BRANCH_OBSERVATION = "绿色灯笼"


def png(color):
    output = BytesIO()
    Image.new("RGB", (640, 512), color).save(output, format="PNG")
    return output.getvalue()


async def upload(client, identity, *, caption="", branch=None, head=None, data=None):
    target = "/chat/photos" if branch is None else f"/chat/branches/{branch}/photos"
    form = {"request_id": identity, "message": caption}
    if head is not None:
        form["expected_head"] = head
    return await client.post(
        PREFIX + target, data=form,
        files={"image": ("fixture.png", data if data is not None else png("red"), "image/png")},
    )


async def fork(client, cut, *, parent=None, before=False):
    identity = str(uuid4())
    result = await API(client, "POST", "/chat/branches", json={
        "request_id": identity, "cut_turn_id": cut,
        "parent_id": parent, "before_turn": before,
    })
    return identity, result["head_turn_id"]


async def gallery(client, branch=None):
    params = {"branch_id": branch} if branch is not None else {}
    return (await API(client, "GET", "/chat/photos", params=params))["photos"]


async def media(client, identity, branch=None, *, thumbnail=False):
    params = {"thumbnail": str(thumbnail).lower()}
    if branch is not None:
        params["branch_id"] = branch
    return await client.get(PREFIX + f"/chat/photos/{identity}", params=params)


def observed(model, kind, identity, token):
    return any(
        token in message["content"]
        for output, correlation, messages in model.calls
        if output == kind and correlation == identity
        for message in messages
    )


async def main():
    calls = []
    fail_once = True

    async def recognize(upload, caption):
        nonlocal fail_once
        if caption == "temporary" and fail_once:
            fail_once = False
            raise TimeoutError()
        assert Image.open(BytesIO(upload.image)).width == 640
        assert Image.open(BytesIO(upload.thumbnail)).width < 640
        calls.append(caption)
        return BRANCH_OBSERVATION if caption else MAIN_OBSERVATION

    with (
        tempfile.TemporaryDirectory(prefix="nyx-chat-photos-") as directory,
        patch("nyx.api.routes.VisionClient.from_config", return_value=object()),
        patch("nyx.api.routes.describe_photo") as vision,
        patch.dict(os.environ, {
            "NYX_DATABASE_URL": os.environ.get("NYX_CHAT_PHOTOS_TEST_POSTGRES", ""),
        }),
    ):
        async def dispatch(_, upload, caption):
            return await recognize(upload, caption)

        vision.side_effect = dispatch
        folder = Path(directory)
        postgres_url = os.environ.get("NYX_CHAT_PHOTOS_TEST_POSTGRES", "")
        if postgres_url:
            assert postgres_url.startswith("postgresql://photo_test:photo_test@127.0.0.1:")
        model = CONTINUITY["Model"](None)
        async with SUPPORT["fixture"](folder, model, fast=True, postgres=bool(postgres_url), auth_token="photo-test") as (app, client, _):
            async with SUPPORT["stream"](client) as stream:
                identity = str(uuid4())
                response = await upload(client, identity)
                assert response.status_code == 200, response.text
                assert response.json()["event_id"] == identity
                await SUPPORT["terminal"](stream, identity)
                first = await SUPPORT["settled"](app, [identity])
                assert observed(model, "reply", identity, MAIN_OBSERVATION)
                assert (await upload(client, identity)).status_code == 200
                assert (await upload(client, identity, data=png("blue"))).status_code == 409
                assert calls == [""], calls
                assert (await upload(client, str(uuid4()), data=b"not a photo")).status_code == 422
                shown = await gallery(client)
                assert [photo["id"] for photo in shown] == [identity]

                newest = await CONTINUITY["main_chat"](app, client, stream, QUERY)
                assert observed(model, "reply", newest.correlation_id, MAIN_OBSERVATION)

            inherited, head = await fork(client, first.id)
            empty, empty_head = await fork(client, first.id, before=True)
            assert [photo["id"] for photo in await gallery(client, inherited)] == [identity]
            assert await gallery(client, empty) == []

            response = await media(client, identity, inherited)
            assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
            thumbnail = await media(client, identity, inherited, thumbnail=True)
            assert Image.open(BytesIO(thumbnail.content)).width < Image.open(BytesIO(response.content)).width
            assert (await media(client, identity, empty)).status_code == 404

            branch_photo = str(uuid4())
            branch_upload = await upload(client, branch_photo, caption="temporary",
                                         branch=inherited, head=head)
            assert branch_upload.status_code == 503, branch_upload.text
            assert (await media(client, branch_photo, inherited)).status_code == 404
            branch_upload = await upload(client, branch_photo, caption="temporary",
                                         branch=inherited, head=head)
            assert branch_upload.status_code == 200, branch_upload.text
            retry = await upload(client, branch_photo, caption="temporary",
                                 branch=inherited, head=head)
            assert retry.json() == branch_upload.json()
            assert calls.count("temporary") == 1
            assert observed(model, "branch_reply", branch_photo, BRANCH_OBSERVATION)
            assert (await media(client, branch_photo)).status_code == 404
            assert (await media(client, branch_photo, empty)).status_code == 404

            nested, nested_head = await fork(client, branch_photo, parent=inherited)
            assert {photo["id"] for photo in await gallery(client, nested)} == {identity, branch_photo}
            isolated = await CONTINUITY["branch_reply"](client, empty, empty_head, QUERY)
            assert not observed(model, "branch_reply", isolated["id"], BRANCH_OBSERVATION)
            assert not observed(model, "branch_reply", isolated["id"], MAIN_OBSERVATION)

        model = CONTINUITY["Model"](None)
        async with SUPPORT["fixture"](folder, model, fast=True, postgres=bool(postgres_url), auth_token="photo-test") as (app, client, _):
            reprise = await CONTINUITY["branch_reply"](client, nested, nested_head, QUERY)
            assert observed(model, "branch_reply", reprise["id"], BRANCH_OBSERVATION)
            assert (await media(client, branch_photo, nested)).status_code == 200
            async with SUPPORT["stream"](client) as stream:
                main_recall = await CONTINUITY["main_chat"](app, client, stream, QUERY)
            assert observed(model, "reply", main_recall.correlation_id, MAIN_OBSERVATION)
            assert not observed(model, "reply", main_recall.correlation_id, BRANCH_OBSERVATION)
    print("PASS: photo vision admission, replay, restart, gallery and branch scope")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
