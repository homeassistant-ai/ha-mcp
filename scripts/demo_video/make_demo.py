"""Build docs/img/demo.webp from a real, throwaway Home Assistant.

    uv run playwright install chromium
    uv run python scripts/demo_video/make_demo.py

If Chromium misses system libraries on Ubuntu, Debian or in WSL, run
"uv run playwright install-deps chromium" once.

Starts a fresh Home Assistant on 127.0.0.1:18133 with a simulated garage door,
replays the HA-MCP calls in story.json (an AI assistant made them in a test
run), takes the screenshots, and renders them next to the recreated chat.

To change a scene, edit it in story.json and run make_demo.py again. After
changing only chat texts, durations or page.html, add --render-only: it reuses
the screenshots of the last run in local/demo-video/. To use an installed
Chromium instead of Playwright's own, set CHROMIUM to its path.

furnish() sets up what exists before the first scene, including the first phone
and the dashboard; the garage door comes from configuration.yaml. tell_story()
takes the screenshots and names the texts it waits for on each page. If you
rename the automation, a phone, the dashboard or the garage door in story.json,
rename it in all of these places that use it. A new scene or screenshot needs
its steps in tell_story().
"""

import argparse
import asyncio
import io
import json
import logging
import os
import shutil
import socket
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import aiohttp
import hass_frontend
from PIL import Image
from playwright.async_api import Browser, Page, Playwright, async_playwright

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
WORK = REPO / "local" / "demo-video"
CONFIG = WORK / "config"
PORT = 18133
URL = f"http://127.0.0.1:{PORT}"
STORY: list[dict[str, Any]] = json.loads((HERE / "story.json").read_text("utf-8"))


async def launch(p: Playwright) -> Browser:
    # Chromium refuses to start its sandbox as root, for example in a container.
    return await p.chromium.launch(
        executable_path=os.environ.get("CHROMIUM"),
        args=["--no-sandbox"] if os.geteuid() == 0 else [],
    )


class HomeAssistant:
    """The throwaway instance, driven through its own REST and WebSocket APIs."""

    client: Any  # HA-MCP's own client, set once the server exists
    process: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        self.http = aiohttp.ClientSession()
        shutil.rmtree(CONFIG, ignore_errors=True)
        CONFIG.mkdir(parents=True)
        shutil.copy(HERE / "configuration.yaml", CONFIG)
        (CONFIG / "automations.yaml").write_text("[]")
        # The first storage version: Home Assistant fills in all other settings.
        network = {"server_host": ["127.0.0.1"], "server_port": PORT}
        (CONFIG / ".storage").mkdir()
        (CONFIG / ".storage" / "http").write_text(
            json.dumps({"version": 1, "key": "http", "data": network})
        )
        with (CONFIG / "output.log").open("w") as log:
            self.process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "homeassistant",
                "-c",
                str(CONFIG),
                "--skip-pip",
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "HOME": str(CONFIG)},
            )
        await self._wait_until_up(self.process)
        client = {"client_id": f"{URL}/"}
        user = {
            "name": "Alex",
            "username": "demo",
            "password": "demo",
            "language": "en",
        }
        code = await self.request(
            "POST", "/api/onboarding/users", json={**client, **user}
        )
        grant = {"grant_type": "authorization_code", "code": code["auth_code"]}
        self.tokens = await self.request(
            "POST", "/auth/token", data={**client, **grant}
        )
        self.http.headers["Authorization"] = f"Bearer {self.tokens['access_token']}"
        await self.request("POST", "/api/onboarding/core_config", json={})
        await self.request("POST", "/api/onboarding/analytics", json={})
        redirect = {**client, "redirect_uri": f"{URL}/"}
        await self.request("POST", "/api/onboarding/integration", json=redirect)
        # Until then, pages show a "Home Assistant is starting" message.
        for _ in range(60):
            if (await self.request("GET", "/api/core/state"))["state"] == "RUNNING":
                return
            await asyncio.sleep(1)
        raise RuntimeError(f"Startup did not finish, see {CONFIG}/output.log")

    async def _wait_until_up(self, process: asyncio.subprocess.Process) -> None:
        for _ in range(60):
            if process.returncode is not None:
                break
            try:
                async with self.http.get(f"{URL}/manifest.json") as response:
                    if response.ok:
                        return
            except aiohttp.ClientError:
                pass  # Not listening yet, try again.
            await asyncio.sleep(1)
        raise RuntimeError(f"Home Assistant did not start, see {CONFIG}/output.log")

    async def stop(self) -> None:
        await self.http.close()
        if self.process and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 30)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        async with self.http.request(method, URL + path, **kwargs) as response:
            response.raise_for_status()
            return await response.json()

    async def command(self, kind: str, **fields: Any) -> Any:
        return await self.client.run_ws_command({"type": kind, **fields})

    async def add_phone(self, name: str) -> None:
        """Register a phone the way the companion app does."""
        phone = {
            "device_id": name,
            "device_name": name,
            "app_id": "io.homeassistant.companion.android",
            "app_name": "Home Assistant",
            "app_version": "2026.12.1",
            "manufacturer": "Google",
            "model": "Pixel",
            "os_name": "Android",
            "os_version": "16",
            "supports_encryption": False,
            # Makes Home Assistant offer notify.mobile_app_<name>. Nothing is sent.
            "app_data": {"push_token": "demo", "push_url": "http://127.0.0.1:9/"},
        }
        await self.request("POST", "/api/mobile_app/registrations", json=phone)

    async def remove_phone(self, name: str) -> None:
        entries = await self.command("config_entries/get", domain="mobile_app")
        [entry] = [e["entry_id"] for e in entries if e["title"] == name]
        await self.request("DELETE", f"/api/config/config_entries/entry/{entry}")

    async def furnish(self) -> None:
        """What Alex already has before the first question."""
        # About this throwaway setup, not the story. Not reported in a container.
        for issue in await self.repairs():
            if issue["issue_id"] == "deprecated_method":
                await self.command(
                    "repairs/ignore_issue",
                    domain=issue["domain"],
                    issue_id=issue["issue_id"],
                    ignore=True,
                )
        await self.add_phone("Alex phone")
        sunset = {"trigger": "sun", "event": "sunset"}
        night = {"trigger": "time", "at": "23:00:00"}
        for alias, trigger, action, light in (
            ("Porch light at sunset", sunset, "light.turn_on", "light.porch_light"),
            ("Good night", night, "light.turn_off", "light.kitchen"),
        ):
            config = {
                "alias": alias,
                "triggers": [trigger],
                "actions": [{"action": action, "target": {"entity_id": light}}],
            }
            path = f"/api/config/automation/config/{light.removeprefix('light.')}"
            await self.request("POST", path, json=config)
        await self.command(
            "lovelace/dashboards/create",
            url_path="my-home",
            title="My home",
            mode="storage",
        )
        cards = [
            {"type": "heading", "heading": "Downstairs"},
            {"type": "tile", "entity": "light.kitchen"},
            {"type": "tile", "entity": "light.porch_light"},
        ]
        view = {
            "title": "Home",
            "type": "sections",
            "sections": [{"type": "grid", "cards": cards}],
        }
        await self.command(
            "lovelace/config/save", url_path="my-home", config={"views": [view]}
        )

    async def repairs(self) -> list[dict[str, Any]]:
        issues = (await self.command("repairs/list_issues"))["issues"]
        return [issue for issue in issues if not issue["ignored"]]


class HaMcp:
    """Replays the recorded tool calls on this checkout's HA-MCP server."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def tool(self, name: str, args: dict[str, Any]) -> Any:
        result = await self.client.call_tool(name, args)
        print("called", name)
        return json.loads(result.content[0].text)

    async def play(self, scene: int) -> None:
        from ha_mcp.strict_bps import current_strict_bps_ack_key

        # An assistant reads this key in ha_get_skill_guide.
        key = current_strict_bps_ack_key()
        flow_id = ""
        for call in STORY[scene]["calls"]:
            # The key and the repair flow differ in every run.
            filled = json.dumps(call["args"]).replace("$KEY", key)
            args = json.loads(filled.replace("$FLOW", flow_id))
            # A write needs the hash of the config it changes.
            if source := call.get("config_hash_from"):
                current = await self.tool(source["tool"], source["args"])
                args["config_hash"] = current["config_hash"]
            answer = await self.tool(call["tool"], args)
            flow_id = answer.get("flow_id", "")


async def shoot(
    page: Page, name: str, path: str, wait_for: str, scroll_to: str = ""
) -> None:
    await page.goto(URL + path)
    await page.get_by_text(wait_for).first.wait_for(timeout=20_000)
    await asyncio.sleep(1.2)  # page transitions
    if scroll_to:
        heading = page.get_by_text(scroll_to, exact=True).first
        await heading.evaluate("e => e.scrollIntoView({block: 'start'})")
        await asyncio.sleep(0.5)
    await page.screenshot(path=WORK / f"{name}.png")
    print("shot", name)


async def tell_story(ha: HomeAssistant, mcp: HaMcp, page: Page) -> None:
    automations, repairs = "/config/automation", "/config/repairs"
    await shoot(
        page, "automations", f"{automations}/dashboard", "Porch light at sunset"
    )
    await mcp.play(0)
    entity_id = "automation.garage_door_left_open_alert"  # as in story.json
    state = await ha.request("GET", f"/api/states/{entity_id}")
    editor = f"{automations}/edit/{state['attributes']['id']}"
    await shoot(page, "automation", editor, "Garage door opened")

    await shoot(page, "dashboard-before", "/my-home/0", "Porch light")
    await mcp.play(1)
    await shoot(page, "dashboard-after", "/my-home/0", "Garage door")

    await ha.remove_phone("Alex phone")
    await ha.add_phone("Alex new phone")
    # Stands in for the garage door being open for 10 minutes.
    await ha.command(
        "call_service",
        domain="automation",
        service="trigger",
        service_data={"entity_id": entity_id},
    )
    await shoot(page, "repairs-before", repairs, "unknown action")
    await mcp.play(2)
    if left := await ha.repairs():
        raise RuntimeError(f"repairs left after the fix: {left}")
    await shoot(
        page, "automation-fixed", editor, "mobile_app_alex_new_phone", "Then do"
    )
    await shoot(
        page, "repairs-after", repairs, "There are currently no repairs pending"
    )


async def capture() -> None:
    # On a busy port, Home Assistant would open its default port to the network.
    # This raises "Address already in use" first.
    socket.create_server(("127.0.0.1", PORT)).close()
    # After a failed run, --render-only must not mix old and new screenshots.
    for old in WORK.glob("*.png"):
        old.unlink()
    ha = HomeAssistant()
    try:
        await ha.start()
        # Set before the import, which reads them: the demo must not touch the
        # user's own Home Assistant or HA-MCP folder.
        os.environ |= {
            "HOMEASSISTANT_URL": URL,
            "HOMEASSISTANT_TOKEN": ha.tokens["access_token"],
            "HA_MCP_CONFIG_DIR": str(CONFIG / "ha-mcp"),
            "HAMCP_BACKUP_DIR": str(CONFIG / "ha-mcp" / "backups"),
        }
        from ha_mcp._vendor.fastmcp import Client
        from ha_mcp.server import HomeAssistantSmartMCPServer

        logging.disable(logging.CRITICAL)
        server = HomeAssistantSmartMCPServer()
        ha.client = server.client
        async with (
            async_playwright() as p,
            await launch(p) as browser,
            Client(server.mcp) as client,
        ):
            page = await browser.new_page(
                viewport={"width": 430, "height": 390},
                device_scale_factor=2,
                locale="en-US",
                color_scheme="light",
            )
            login = {**ha.tokens, "hassUrl": URL, "clientId": f"{URL}/", "expires": 0}
            stored = json.dumps(json.dumps(login))
            await page.add_init_script(f"localStorage.setItem('hassTokens', {stored})")
            await ha.furnish()
            await tell_story(ha, HaMcp(client), page)
    finally:
        await ha.stop()


def fade(f: dict[str, Any]) -> Iterator[tuple[dict[str, Any], int]]:
    yield {**f, "opacity": 0.35}, 70
    yield {**f, "opacity": 0.7}, 70


def frames() -> Iterator[tuple[dict[str, Any], int]]:
    """Every picture of the animation with its duration in milliseconds."""
    titles = [scene["title"] for scene in STORY]
    shown = STORY[0]["views"][0]["shot"]
    for number, scene in enumerate(STORY):
        first, *later = scene["views"]
        f: dict[str, Any] = {"titles": titles, "scene": number, "done": number}
        f |= {"user": "", "reply": "", "working": False}
        f |= {"under": shown, "over": first["shot"]}
        if shown != first["shot"]:
            yield from fade(f)
        f |= {"under": first["shot"], "opacity": 1}
        yield {**f}, 500
        for end in range(3, len(scene["user"]) + 3, 3):
            yield {**f, "user": scene["user"][:end]}, 70
        f["user"] = scene["user"]
        yield {**f}, 600
        f |= {"reply": scene["working"], "working": True}
        yield {**f}, scene["working_ms"]
        for view in later:
            f["over"] = view["shot"]
            yield from fade(f)
            f |= {"under": view["shot"], "reply": scene["reply"], "working": False}
            if view is later[-1]:
                f["done"] = number + 1
            yield {**f}, view["ms"]
        shown = scene["views"][-1]["shot"]


async def render() -> None:
    static = Path(hass_frontend.where()) / "static"
    for source, name in (
        (HERE / "page.html", "page.html"),
        (REPO / "site/public/icon.svg", "robot.svg"),
        (static / "icons/favicon-192x192.png", "home-assistant.png"),
        (static / "fonts/roboto/Roboto-Regular.woff2", "Roboto-Regular.woff2"),
        (static / "fonts/roboto/Roboto-Bold.woff2", "Roboto-Bold.woff2"),
    ):
        shutil.copy(source, WORK / name)
    images, durations = [], []
    async with async_playwright() as p, await launch(p) as browser:
        page = await browser.new_page(
            viewport={"width": 845, "height": 300}, device_scale_factor=2
        )
        await page.goto((WORK / "page.html").as_uri())
        for frame, duration in frames():
            await page.evaluate("f => show(f)", frame)
            png = await page.screenshot(full_page=True)
            images.append(Image.open(io.BytesIO(png)).convert("RGB"))
            durations.append(duration)
    target = REPO / "docs/img/demo.webp"
    # Lossless: lossy WebP leaves ghosts of the previous picture and is larger here.
    images[0].save(
        target,
        save_all=True,
        append_images=images[1:],
        duration=durations,
        loop=0,
        lossless=True,
        quality=60,
        method=4,
    )
    size = target.stat().st_size / 1e6
    seconds = sum(durations) / 1000
    print(f"{target}: {len(images)} frames, {seconds} s, {size:.2f} MB")


async def main(render_only: bool) -> None:
    if not render_only:
        await capture()
    await render()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="reuse the screenshots of the last run",
    )
    asyncio.run(main(parser.parse_args().render_only))
