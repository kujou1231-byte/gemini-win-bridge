from unittest.mock import MagicMock, AsyncMock
import pytest
from gwb.tools.dispatcher import ToolError
from gwb.tools import gemini_web_tools as gw

@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["aria-selected", "aria-pressed"])
async def test_enter_then_recheck_task(marker):
    page = MagicMock()
    tab = page.get_by_role.return_value.or_.return_value
    selected = False
    async def attr(key, **kwargs):
        return str(selected).lower() if key == marker else None
    async def click(**kwargs):
        nonlocal selected
        selected = True
    tab.get_attribute = attr
    tab.wait_for = AsyncMock()
    tab.click = AsyncMock(side_effect=click)
    tab.is_visible = AsyncMock(return_value=True)
    await gw._require_task_mode(page, select=True)
    await gw._require_task_mode(page, select=False)
    tab.click.assert_awaited_once()
    selected = False
    with pytest.raises(ToolError,match="unconfirmed"):
        await gw._require_task_mode(page, select=False)
    tab.click.assert_awaited_once()

@pytest.mark.asyncio
async def test_no_tab_no_prompt(monkeypatch):
    page = MagicMock(url="https://gemini.google.com/u/1/app")
    page.bring_to_front = AsyncMock()
    page.get_by_role.return_value.or_.return_value.wait_for = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(gw, "_page_state_issue", AsyncMock(return_value=None))
    with pytest.raises(ToolError,match="blocked"):
        await gw._send_prompt_on_page(page,"test",[],enable_mcp=False)
    page.keyboard.insert_text.assert_not_called()
    page.keyboard.press.assert_not_called()
