"""The login view page on a phone: a tap must focus a real text field (that is what makes the
phone open its keyboard), and text that arrives only through `input` events must reach the
stream as key events. Runs the served page in a real Chromium; skipped where none is installed.
"""
import asyncio

import pytest
from aiohttp.test_utils import TestServer
from patchright.async_api import Error, async_playwright

from mcp104.browser.cdp_stream import CdpLoginStream
from mcp104.web.auth_server import create_auth_app
from tests.test_auth_server import FakeStream


async def _wait_for(condition):
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was not met in time")


@pytest.mark.asyncio
async def test_phone_tap_focuses_a_text_field_and_its_text_reaches_the_stream():
    stream = FakeStream()

    def keys():
        return [e["key"] for e in stream.dispatched if e["type"] == "keydown"]

    async with TestServer(create_auth_app({"tok": stream}.get)) as server, async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Error as exc:
            pytest.skip(f"no Chromium for this test: {str(exc).splitlines()[0]}")
        context = await browser.new_context(**p.devices["Pixel 5"])
        page = await context.new_page()
        await page.goto(str(server.make_url("/auth/tok")))
        await _wait_for(lambda: stream.viewers)
        await page.evaluate("document.getElementById('screen').style.height = '200px'")
        active = "document.activeElement.id"
        assert await page.evaluate(active) != "typing"

        await page.touchscreen.tap(100, 120)
        assert await page.evaluate(active) == "typing"
        # Focusing must not swallow the release: 104 needs both halves to see a click.
        await _wait_for(lambda: len([e for e in stream.dispatched if e["type"] == "mouse"
                                     and e["event"] != "mouseMoved"]) >= 2)
        assert [e["event"] for e in stream.dispatched if e["type"] == "mouse"
                and e["event"] != "mouseMoved"] == ["mousePressed", "mouseReleased"]

        # execCommand fires `input` without `keydown`, as Android keyboards do.
        await page.evaluate("""() => {
            document.execCommand('insertText', false, 'aB1');
            document.execCommand('delete');
            document.execCommand('delete');
            document.execCommand('insertLineBreak');
        }""")
        await _wait_for(lambda: len(keys()) >= 6)
        assert keys() == ["a", "B", "1", "Backspace", "Backspace", "Enter"]

        # A word still being composed is committed to the old field before the next tap lands.
        stream.dispatched.clear()
        cdp = await context.new_cdp_session(page)
        await cdp.send("Input.imeSetComposition", {"text": "xy", "selectionStart": 2, "selectionEnd": 2})
        assert keys() == []
        await page.touchscreen.tap(50, 150)
        await _wait_for(lambda: any(e.get("event") == "mousePressed" for e in stream.dispatched))
        order = [e.get("key") or e["event"] for e in stream.dispatched
                 if e["type"] == "keydown" or e.get("event") == "mousePressed"]
        assert order == ["x", "y", "mousePressed"]

        # A physical keyboard is still sent exactly once.
        stream.dispatched.clear()
        await page.keyboard.type("q")
        await page.keyboard.press("Backspace")
        await _wait_for(lambda: len(keys()) >= 2)
        await asyncio.sleep(0.2)
        assert keys() == ["q", "Backspace"]
        await browser.close()


_LOGIN_PAGE = """
<style>body { margin: 0 } input, button, iframe { position: absolute; width: 400px; height: 100px; border: 0 }</style>
<input id="account" style="left:200px; top:200px">
<button style="left:200px; top:500px" onclick="document.title += 'clicked'">pick</button>
<iframe style="left:900px; top:200px" srcdoc="<style>body{margin:0}</style>
  <input id='inner' style='width:400px;height:100px;border:0'>"></iframe>
"""


@pytest.mark.asyncio
async def test_phone_keyboard_opens_only_on_text_fields_and_buttons_are_clicked():
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Error as exc:
            pytest.skip(f"no Chromium for this test: {str(exc).splitlines()[0]}")
        remote = await (await browser.new_context(viewport={"width": 1920, "height": 1080})).new_page()
        await remote.set_content(_LOGIN_PAGE)
        stream = CdpLoginStream(remote)
        await stream.start()
        async with TestServer(create_auth_app({"tok": stream}.get)) as server:
            context = await browser.new_context(**p.devices["Pixel 5"])
            page = await context.new_page()
            received = []
            page.on("websocket", lambda ws: ws.on("framereceived", received.append))
            await page.goto(str(server.make_url("/auth/tok")))
            await _wait_for(lambda: any('"fields"' in str(m) for m in received))
            await _wait_for(lambda: any('"frame"' in str(m) for m in received))
            await asyncio.sleep(0.2)

            async def tap(x, y):
                box = await page.locator("#screen").bounding_box()
                await page.touchscreen.tap(box["x"] + x * box["width"] / 1920, box["y"] + y * box["height"] / 1080)
                await asyncio.sleep(0.3)
                return await page.evaluate("document.activeElement.id") == "typing"

            assert await tap(400, 250), "a text field opens the keyboard"
            await page.evaluate("document.execCommand('insertText', false, 'me')")
            await asyncio.sleep(0.3)
            assert await remote.locator("#account").input_value() == "me"

            assert not await tap(400, 550), "a button closes the keyboard"
            assert await remote.title() == "clicked"

            assert await tap(1100, 250), "a text field inside an iframe opens the keyboard"
            await stream.stop()
            await browser.close()
