"""Generic Chrome automation — launch a browser, speak CDP to it, read replies.

Nothing in here knows what the browser is being driven *for*. Rowsetta uses it to
reach Chrome's on-device Translator API.

    from rowsetta.driver import Chrome
    async with Chrome(user_dir=..., port=38223, headless=True) as driver:
        await driver.send_cmd("Runtime.evaluate", params={...}, get_res=True)
"""
from .cdp import Small_Zombie as Chrome
from .launcher import ChromeLauncher
from .logging_mixin import LoggerMixin
from .ws_client import CDPError, WebsocketClient

__all__ = ["Chrome", "ChromeLauncher", "LoggerMixin", "WebsocketClient", "CDPError"]
