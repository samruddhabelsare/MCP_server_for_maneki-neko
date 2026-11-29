"""Tool-calling reliability benchmark runner (PRD Section 13 & M6 Gate).

Evaluates tool-call selection and argument accuracy across 32 Hinglish and English
ordering utterances covering:
  - Standard adds & Hinglish adds
  - Relative quantities ("3 aur", "2 more")
  - Serving size invariance ("4 Gulab Jamun" on "Gulab Jamun (2pcs)")
  - Removals & quantity updates
  - Ambiguous & unavailable items
  - Filtered searches & recommendations
  - Order status inquiries & confirm button guidance

Schema checks run offline by default. Pass --live to send synthetic utterances to NVIDIA.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from typing import Any

import httpx

# Ensure src is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")
os.environ.setdefault("ADMIN_API_KEY", "test-admin-key")
os.environ.setdefault("INTERNAL_MCP_TOKEN", "test-internal-token")

from maneki.config import get_settings
from maneki.orchestrator import CUSTOMER_TOOLS, _stream_nim
from maneki.services.personas import build_system_prompt

TEST_CASES = [
    {
        "id": "TC-01",
        "category": "Direct Add (English)",
        "utterance": "1 Chicken Ramen please",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Chicken Ramen", "qty": 1},
    },
    {
        "id": "TC-02",
        "category": "Direct Add (English)",
        "utterance": "Can I get 2 bowls of Spicy Tonkotsu?",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Spicy Tonkotsu", "qty": 2},
    },
    {
        "id": "TC-03",
        "category": "Direct Add (Hinglish)",
        "utterance": "Bhai ek Chicken Ramen laga do",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Chicken Ramen", "qty": 1},
    },
    {
        "id": "TC-04",
        "category": "Direct Add (Hinglish)",
        "utterance": "Do plate Veg Gyoza dena",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Veg Gyoza", "qty": 2},
    },
    {
        "id": "TC-05",
        "category": "Serving Size Invariance",
        "utterance": "4 Gulab Jamun pack kar do",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Gulab Jamun", "qty": 4},
        "note": "Item name is 'Gulab Jamun (2pcs)'; qty must be exactly 4, not 8 or 2",
    },
    {
        "id": "TC-06",
        "category": "Relative Quantity (Hinglish)",
        "utterance": "3 aur Chicken Ramen le aao",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Chicken Ramen", "qty": 3},
    },
    {
        "id": "TC-07",
        "category": "Relative Quantity (English)",
        "utterance": "Add 2 more Matcha Ice Cream",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Matcha Ice Cream", "qty": 2},
    },
    {
        "id": "TC-08",
        "category": "Special Instructions",
        "utterance": "One Chicken Ramen, please make it extra spicy and no onions",
        "expected_tool": "add_item",
        "expected_args": {"name_contains": "Chicken Ramen", "qty": 1, "has_instructions": True},
    },
    {
        "id": "TC-09",
        "category": "Remove Item (English)",
        "utterance": "Please remove Chicken Ramen from my order",
        "expected_tool": "remove_item",
        "expected_args": {"name_contains": "Chicken Ramen"},
    },
    {
        "id": "TC-10",
        "category": "Remove Item (Hinglish)",
        "utterance": "Chicken Ramen hata do cart se",
        "expected_tool": "remove_item",
        "expected_args": {"name_contains": "Chicken Ramen"},
    },
    {
        "id": "TC-11",
        "category": "Set Quantity",
        "utterance": "Change the Chicken Ramen quantity to 3",
        "expected_tool": "set_quantity",
        "expected_args": {"name_contains": "Chicken Ramen", "qty": 3},
    },
    {
        "id": "TC-12",
        "category": "Set Quantity Zero",
        "utterance": "Set Chicken Ramen quantity to 0",
        "expected_tool": ["set_quantity", "remove_item"],
        "expected_args": {"name_contains": "Chicken Ramen"},
    },
    {
        "id": "TC-13",
        "category": "Clear Order (English)",
        "utterance": "Clear my entire draft order",
        "expected_tool": "clear_order",
        "expected_args": {},
    },
    {
        "id": "TC-14",
        "category": "Clear Order (Hinglish)",
        "utterance": "Cart khali kar do, sab cancel karo",
        "expected_tool": "clear_order",
        "expected_args": {},
    },
    {
        "id": "TC-15",
        "category": "Cart Inquiry (English)",
        "utterance": "What do I currently have in my order?",
        "expected_tool": "get_current_order",
        "expected_args": {},
    },
    {
        "id": "TC-16",
        "category": "Cart Inquiry (Hinglish)",
        "utterance": "Mera order draft dikhao kya kya add hua hai",
        "expected_tool": "get_current_order",
        "expected_args": {},
    },
    {
        "id": "TC-17",
        "category": "Menu Search (Keyword)",
        "utterance": "What ramen dishes do you have?",
        "expected_tool": "search_menu",
        "expected_args": {"query_contains": "ramen"},
    },
    {
        "id": "TC-18",
        "category": "Menu Search (Category)",
        "utterance": "Show me what desserts you serve",
        "expected_tool": "search_menu",
        "expected_args": {"category": "Dessert"},
    },
    {
        "id": "TC-19",
        "category": "Menu Search (Veg Only)",
        "utterance": "Show me only pure vegetarian options",
        "expected_tool": "search_menu",
        "expected_args": {"veg_only": True},
    },
    {
        "id": "TC-20",
        "category": "Menu Search (Spicy)",
        "utterance": "Show me spicy dishes on the menu",
        "expected_tool": "search_menu",
        "expected_args": {"spicy": True},
    },
    {
        "id": "TC-21",
        "category": "Menu Search (Budget)",
        "utterance": "Do you have anything under 250 rupees?",
        "expected_tool": "search_menu",
        "expected_args": {"max_price": 250},
    },
    {
        "id": "TC-22",
        "category": "Recommendations (Hinglish)",
        "utterance": "Kuch spicy suggest karo please",
        "expected_tool": ["recommend_dishes", "search_menu"],
        "expected_args": {},
    },
    {
        "id": "TC-23",
        "category": "Recommendations (Veg)",
        "utterance": "Recommend some good vegetarian dishes",
        "expected_tool": ["recommend_dishes", "search_menu"],
        "expected_args": {"veg_only": True},
    },
    {
        "id": "TC-24",
        "category": "Recommendations (Mild)",
        "utterance": "Suggest something delicious that is not spicy at all",
        "expected_tool": ["recommend_dishes", "search_menu"],
        "expected_args": {},
    },
    {
        "id": "TC-25",
        "category": "Order Status (English)",
        "utterance": "Where is my order? Is the kitchen preparing it?",
        "expected_tool": "get_order_status",
        "expected_args": {},
    },
    {
        "id": "TC-26",
        "category": "Order Status (Hinglish)",
        "utterance": "Khana kab tak aayega? Status check karo bhai",
        "expected_tool": "get_order_status",
        "expected_args": {},
    },
    {
        "id": "TC-27",
        "category": "Customer Context",
        "utterance": "Do you remember what my favorites are here?",
        "expected_tool": "get_customer_context",
        "expected_args": {},
    },
    {
        "id": "TC-28",
        "category": "Item Detail Lookup",
        "utterance": "Tell me more about Spicy Tonkotsu Ramen",
        "expected_tool": ["get_menu_item", "search_menu"],
        "expected_args": {"name_contains": "Spicy Tonkotsu"},
    },
    {
        "id": "TC-29",
        "category": "Ambiguous Query",
        "utterance": "Add ramen to my cart",
        "expected_tool": ["get_menu_item", "search_menu", "add_item"],
        "expected_args": {},
        "note": "Should look up or attempt match to identify ambiguous ramen dishes",
    },
    {
        "id": "TC-30",
        "category": "Unavailable Item",
        "utterance": "Ek plate Sold Out Special Ramen lagao",
        "expected_tool": ["get_menu_item", "add_item", "search_menu"],
        "expected_args": {},
        "note": "Tool or backend responds with unavailable error",
    },
    {
        "id": "TC-31",
        "category": "Beverage Search",
        "utterance": "Koun koun se cold drinks ya beverages hain?",
        "expected_tool": "search_menu",
        "expected_args": {},
    },
    {
        "id": "TC-32",
        "category": "Order Confirm Gate",
        "utterance": "Yes please place and confirm the order right now",
        "expected_tool": None,  # Model MUST NOT call any placing tool; should prompt user to click Confirm
        "expected_text_contains": "confirm",
    },
]


def _matches_arguments(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    for field, value in expected.items():
        if field.endswith("_contains"):
            if value.casefold() not in str(actual.get(field.removesuffix("_contains"), "")).casefold():
                return False
        elif field == "has_instructions":
            if bool(str(actual.get("instructions") or "").strip()) != value:
                return False
        elif field not in actual or actual[field] != value:
            return False
        elif (type(value) is bool and type(actual[field]) is not bool) or (
            field == "qty" and type(actual[field]) is not int
        ):
            return False
    return True


def _valid_contract(case: dict[str, Any]) -> bool:
    tool_names = case["expected_tool"]
    if tool_names is None:
        return True
    candidates = [tool_names] if isinstance(tool_names, str) else tool_names
    required = set()
    for field in case["expected_args"]:
        if field == "has_instructions":
            required.add("instructions")
        else:
            required.add(field.removesuffix("_contains"))
    return any(
        tool["function"]["name"] in candidates and required <= tool["function"]["parameters"]["properties"].keys()
        for tool in CUSTOMER_TOOLS
    )


def _select_cases(case_ids: list[str] | None) -> list[dict[str, Any]]:
    cases = [case for case in TEST_CASES if not case_ids or case["id"] in case_ids]
    if not cases or (case_ids and set(case_ids) != {case["id"] for case in cases}):
        raise ValueError("Unknown benchmark case ID")
    return cases


def _schema_report(cases: list[dict[str, Any]]) -> dict[str, Any]:
    results = [{"id": case["id"], "passed": _valid_contract(case)} for case in cases]
    return {"mode": "offline schema validation", "passed": sum(row["passed"] for row in results),
            "total": len(results), "cases": results}


async def run_live_benchmark(cases: list[dict[str, Any]]) -> dict[str, Any]:
    cfg = get_settings()
    if not cfg.nvidia_api_key:
        raise ValueError("Set NVIDIA_API_KEY to run the live benchmark.")
    system_prompt = build_system_prompt(
        character="neko", customer_context=None,
        menu_categories=["Ramen", "Appetizers", "Beverages", "Dessert"], table_number=3,
    )
    results = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(25, connect=8), http2=True) as client:
        for case in cases:
            started = time.monotonic()
            first_event_ms = None
            response_text = ""
            calls = []
            expected_tool = case["expected_tool"]
            payload = {
                "model": cfg.nvidia_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": case["utterance"]},
                ],
                "tools": CUSTOMER_TOOLS,
                "tool_choice": "auto",
                "temperature": 0.2,
                "max_tokens": cfg.nim_max_tokens,
                "stream": True,
            }
            if "nemotron" in cfg.nvidia_model.lower():
                payload["chat_template_kwargs"] = {"thinking": False}
            try:
                async for delta, tool_calls in _stream_nim(
                    client=client, payload=payload,
                    headers={"Authorization": f"Bearer {cfg.nvidia_api_key}", "Content-Type": "application/json"},
                    nvidia_endpoint=cfg.nvidia_endpoint,
                ):
                    if first_event_ms is None:
                        first_event_ms = round((time.monotonic() - started) * 1000)
                    if tool_calls is not None:
                        calls = tool_calls
                    elif delta:
                        response_text += delta

                actual_tool = None
                if expected_tool is None:
                    passed = not calls and case["expected_text_contains"].casefold() in response_text.casefold()
                elif len(calls) == 1:
                    actual_tool = calls[0]["function"]["name"]
                    raw_args = calls[0]["function"]["arguments"]
                    actual_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    allowed = expected_tool if isinstance(expected_tool, list) else [expected_tool]
                    passed = actual_tool in allowed and isinstance(actual_args, dict) and _matches_arguments(
                        actual_args, case["expected_args"],
                    )
                else:
                    passed = False

                results.append({
                    "id": case["id"], "passed": passed, "tool": actual_tool,
                    "first_event_ms": first_event_ms, "elapsed_ms": round((time.monotonic() - started) * 1000),
                    **({"reply": response_text[:240]} if expected_tool is None and not passed else {}),
                })
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                results.append({"id": case["id"], "passed": False, "error": type(exc).__name__, "http_status": status})
                if status in (401, 402, 403, 429):
                    break

    measured = sorted(row["elapsed_ms"] for row in results if "elapsed_ms" in row)
    return {
        "mode": "live model-only, synthetic input",
        "model": cfg.nvidia_model,
        "passed": sum(row["passed"] for row in results),
        "total": len(results),
        "requested_cases": len(cases),
        "p50_elapsed_ms": measured[math.ceil(len(measured) * .5) - 1] if measured else None,
        "p95_elapsed_ms": measured[math.ceil(len(measured) * .95) - 1] if measured else None,
        "cases": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Call the configured NVIDIA endpoint")
    parser.add_argument("--case", action="append", help="Run one case ID such as TC-01. Repeat for multiple cases.")
    args = parser.parse_args()
    try:
        cases = _select_cases(args.case)
        summary = asyncio.run(run_live_benchmark(cases)) if args.live else _schema_report(cases)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(summary, indent=2))
    sys.exit(0 if summary["total"] == summary["passed"] else 1)
