"""Verify all four read tools over HTTP with a real MCP client."""

import argparse
import asyncio

from mcp import Client, types

EXPECTED_TOOLS = {"list_courses", "course_details", "upcoming_cohorts", "enrollment_faq"}


async def check(url: str, mode: str, name: str) -> None:
    async with Client(
        url, mode=mode, client_info=types.Implementation(name=name, version="1.0")
    ) as client:
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} >= EXPECTED_TOOLS
        results = {}
        for tool, arguments in (
            ("list_courses", {}),
            ("course_details", {"course": "de-zoomcamp", "module": 3}),
            ("upcoming_cohorts", {}),
            ("enrollment_faq", {"course": "de-zoomcamp"}),
        ):
            result = await client.call_tool(tool, arguments)
            assert not result.is_error, f"{tool} returned an error"
            results[tool] = result.structured_content
        details = results["course_details"]
        assert details["course_url"] == "https://datatalks.club/courses/de-zoomcamp"
        assert details["syllabus"][0]["number"] == 3
        assert details["syllabus"][0]["lessons"]
        assert any(course["slug"] == "de-zoomcamp" for course in results["list_courses"]["courses"])
        assert "cohorts" in results["upcoming_cohorts"]
        assert "questions" in results["enrollment_faq"]
        cohort = details["next_cohort"]
        start = cohort["start_date"] if cohort else "no announced start"
        print(f"{url} | {mode} | {name} | {start} | {details['syllabus'][0]['title']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--mode", choices=("legacy", "2026-07-28"), default="legacy")
    parser.add_argument("--name", default="DTC MCP Smoke")
    args = parser.parse_args()
    asyncio.run(check(args.url, args.mode, args.name))
