#!/usr/bin/env python3
"""Notion Memory MCP Server — v2 MCPServer style (mcp>=2.0).

Exposes Notion as a memory tier for AI agents via Model Context Protocol.

Tools:
  notion_search(query)                    find pages/databases
  notion_read(page_id)                    read page content as text
  notion_save(title, content)             upsert a page by exact title
  notion_append(page_id, text)            append paragraph to a page
  notion_query_db(db_id, filter_...)      query database rows

Env:
  NOTION_API_TOKEN            required
  NOTION_MEMORY_PARENT_ID     optional default parent for created pages
"""

import os
import re

import httpx
from mcp.server import MCPServer
from mcp.server.stdio import stdio_server

NOTION_TOKEN = os.getenv("NOTION_API_TOKEN", "")
API = "https://api.notion.com/v1"
HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

mcp = MCPServer(
    name="notion-memory",
    instructions=(
        "Notion memory tier tools. Workflow: search first to locate pages, "
        "then read/query. Use save for durable knowledge (upserts by exact "
        "title). No delete tool by design - destructive ops stay human-only."
    ),
)


async def _notion(method: str, path: str, payload: dict | None = None) -> dict:
    url = f"{API}{path}"
    async with httpx.AsyncClient(timeout=30) as client:
        if method == "GET":
            r = await client.get(url, headers=HEADERS)
        elif method == "POST":
            r = await client.post(url, headers=HEADERS, json=payload or {})
        elif method == "PATCH":
            r = await client.patch(url, headers=HEADERS, json=payload or {})
        else:  # DELETE
            r = await client.delete(url, headers=HEADERS)
    r.raise_for_status()
    return r.json()


def _plain(rich) -> str:
    if isinstance(rich, dict):
        rich = [rich]
    return "".join(t.get("plain_text", "") for t in rich or [])


def _page_title(page: dict) -> str:
    props = page.get("properties", {})
    tp = next((v for v in props.values() if v.get("type") == "title"), {})
    return _plain(tp.get("title")) or "(untitled)"


def _blocks_to_text(blocks: list[dict]) -> str:
    lines = []
    for b in blocks:
        btype = b.get("type", "?")
        data = b.get(btype, {})
        text = _plain(data.get("rich_text"))
        if btype == "child_page":
            text = f"[page: {b['child_page'].get('title', '')}]"
        elif btype == "child_database":
            text = f"[database: {b['child_database'].get('title', '')}]"
        prefix = ""
        if btype.startswith("heading_"):
            prefix = "#" * int(btype[-1]) + " "
        elif btype in ("bulleted_list_item", "numbered_list_item"):
            prefix = "- "
        elif btype == "to_do":
            prefix = "- [x] " if data.get("checked") else "- [ ] "
        if text:
            lines.append(prefix + text)
        elif btype == "divider":
            lines.append("---")
    return "\n".join(lines)


def _md_to_blocks(text: str) -> list[dict]:
    """Convert markdown-ish plain text into Notion blocks."""
    blocks: list[dict] = []
    for para in [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]:
        m = re.match(r"^(#{1,3})\s+(.*)", para)
        if m and "\n" not in para:
            lvl = len(m.group(1))
            blocks.append({
                "object": "block",
                "type": f"heading_{lvl}",
                f"heading_{lvl}": {"rich_text": [{"type": "text", "text": {"content": m.group(2)}}]},
            })
            continue
        raw_lines = [l for l in para.split("\n") if l.strip()]
        bullet_lines = [l for l in raw_lines if l.lstrip().startswith(("- ", "* "))]
        if bullet_lines and len(bullet_lines) == len(raw_lines):
            for l in bullet_lines:
                blocks.append({
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": l.lstrip("- *").strip()}}]},
                })
            continue
        blocks.append({
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": para}}]},
        })
    return blocks[:100]


# ------------------------------------------------------------------ tools

@mcp.tool(description="Search Notion pages and databases by title/content. Locate things here first.")
async def notion_search(query: str) -> str:
    res = await _notion("POST", "/search", {"query": query, "page_size": 10})
    lines = []
    for item in res.get("results", []):
        obj = item["object"]
        title = _page_title(item) if obj == "page" else (_plain(item.get("title")) or "(untitled db)")
        icon = (item.get("icon") or {}).get("emoji", "")
        lines.append(f"{icon} [{obj}] {title}  | id={item['id']}")
    return "\n".join(lines) or "No results."


@mcp.tool(description="Read a Notion page's full content as structured plain text.")
async def notion_read(page_id: str) -> str:
    pid = page_id.replace("-", "")
    page = await _notion("GET", f"/pages/{pid}")
    title = _page_title(page)
    body_blocks: list[dict] = []
    cursor = None
    while True:
        path = f"/blocks/{pid}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
        res = await _notion("GET", path)
        body_blocks += res.get("results", [])
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    body = _blocks_to_text(body_blocks)
    return f"# {title}\n\n{body}"


@mcp.tool(description="Create a Notion page, or replace the body of the page with this exact title. Markdown-ish input (# heading, - bullets).")
async def notion_save(title: str, content: str) -> str:
    res = await _notion("POST", "/search", {"query": title, "page_size": 5})
    target_id = next(
        (
            item["id"]
            for item in res.get("results", [])
            if item["object"] == "page" and _page_title(item).strip() == title.strip()
        ),
        None,
    )
    blocks = _md_to_blocks(content)
    if target_id:
        old = await _notion("GET", f"/blocks/{target_id}/children?page_size=100")
        for b in reversed(old.get("results", [])):
            await _notion("DELETE", f"/blocks/{b['id']}")
        if blocks:
            # chunk to 100-block API limit per call
            for i in range(0, len(blocks), 100):
                await _notion("PATCH", f"/blocks/{target_id}/children", {"children": blocks[i:i+100]})
        return f"Updated existing page '{title}' ({len(blocks)} blocks). id={target_id}"
    parent = os.getenv("NOTION_MEMORY_PARENT_ID", "")
    if parent:
        payload = {
            "parent": {"type": "page_id", "page_id": parent.replace("-", "")},
            "properties": {"title": {"title": [{"text": {"content": title}}]}},
        }
    else:
        # workspace-level pages need parent.workspace = true (boolean, not object)
        payload = {
            "parent": {"workspace": True},
            "properties": {"title": {"title": [{"text": {"content": title}}]}},
        }
    page = await _notion("POST", "/pages", payload)
    pid = page["id"]
    for i in range(0, len(blocks), 100):
        await _notion("PATCH", f"/blocks/{pid}/children", {"children": blocks[i:i+100]})
    return f"Created page '{title}'. id={pid}"


@mcp.tool(description="Append a paragraph block to an existing page (running logs, notes).")
async def notion_append(page_id: str, text: str) -> str:
    pid = page_id.replace("-", "")
    block = {
        "object": "block",
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]},
    }
    await _notion("PATCH", f"/blocks/{pid}/children", {"children": [block]})
    return "Appended"


@mcp.tool(description="Query a Notion database's rows. Optional exact-match filter on a select/title property.")
async def notion_query_db(
    db_id: str,
    filter_property: str | None = None,
    filter_value: str | None = None,
) -> str:
    did = db_id.replace("-", "")
    payload: dict = {"page_size": 50}
    if filter_property and filter_value:
        payload["filter"] = {"property": filter_property, "select": {"equals": filter_value}}
    res = await _notion("POST", f"/databases/{did}/query", payload)
    rows = []
    for row in res.get("results", []):
        cells = []
        for prop, val in row.get("properties", {}).items():
            vtype = val.get("type")
            if vtype == "title":
                cells.append(_plain(val.get("title")))
            elif vtype == "select" and val.get("select"):
                cells.append(f"{prop}: {val['select']['name']}")
            elif vtype == "status" and val.get("status"):
                cells.append(f"{prop}: {val['status']['name']}")
            elif vtype == "number" and val.get("number") is not None:
                cells.append(f"{prop}: {val['number']}")
            elif vtype == "url" and val.get("url"):
                cells.append(val["url"])
        rows.append(" | ".join(c for c in cells if c))
    return "\n".join(rows) or "No rows matched."


def main() -> None:
    if not NOTION_TOKEN:
        raise SystemExit("Set NOTION_API_TOKEN environment variable first.")
    mcp.run(transport="stdio")  # manages its own event loop


if __name__ == "__main__":
    main()
