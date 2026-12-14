"""Web search as a tool a bot may use.

The server decides what is possible: settings.WEB_SEARCH_BACKEND names one
search backend, or none. The researcher decides what each bot does with it, on
the bot's admin page: off, the open web, or only listed sites, and how much.

A backend is a class with one method::

    async def search(self, query, *, sites, num_results) -> list[SearchResult]

`sites` is empty for the open web, otherwise the only sites to search.
"""

import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import urlparse

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import import_string
from kani import AIFunction

from .moderation import moderate_message

logger = logging.getLogger(__name__)

TOOL_NAME = "web_search"
# Seconds one search may take before the model is told it failed.
SEARCH_TIMEOUT = 10
DESCRIPTION = (
    "Search the web. Returns a few results, each with its address, date and "
    "text. Use it when the answer depends on facts you are not sure of or that "
    "may have changed."
)


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    text: str
    published: str | None = None


def is_set_up() -> bool:
    """Whether this server has a search backend at all."""
    return bool(getattr(settings, "WEB_SEARCH_BACKEND", ""))


def sites_of(bot) -> list[str]:
    """The researcher's sites, one per line, reduced to bare host names."""
    sites = []
    for line in (bot.web_search_sites or "").splitlines():
        line = line.strip()
        if not line:
            continue
        host = urlparse(line if "//" in line else f"//{line}").hostname or ""
        host = host.lower().removeprefix("www.")
        if host and host not in sites:
            sites.append(host)
    return sites


def format_results(results) -> str:
    """What the model reads. The date is here, not in the bot's prompt, so the
    prompt stays exactly what the researcher wrote."""
    header = f"Web search run on {timezone.localdate().isoformat()}."
    if not results:
        return f"{header} No results."
    lines = [header]
    for i, r in enumerate(results, 1):
        lines += [
            "",
            f"[{i}] {r.title}",
            r.url,
            f"Published: {r.published or 'unknown'}",
            r.text,
        ]
    return "\n".join(lines)


def search_tools(bot, searches_so_far: int = 0) -> list[AIFunction]:
    """The tools to offer the model for one reply: the search tool, or none.

    `searches_so_far` is how many searches this conversation has already made.
    """
    if bot.web_search == "off" or not is_set_up():
        return []
    sites = sites_of(bot) if bot.web_search == "listed_sites" else []
    if bot.web_search == "listed_sites" and not sites:
        return []
    allowed = min(
        bot.web_search_max_per_reply,
        bot.web_search_max_per_conversation - searches_so_far,
    )
    if allowed <= 0:
        return []
    backend = import_string(settings.WEB_SEARCH_BACKEND)()
    made = 0

    async def web_search(query: str):
        nonlocal made
        if made >= allowed:
            return "Search limit reached. Answer with what you have."
        made += 1
        # The query is built from what the participant said, so it gets the
        # same check as their message, with this bot's thresholds.
        verdict = await sync_to_async(moderate_message, thread_sensitive=False)(
            query, bot
        )
        if verdict.category:
            return "The search was not run. Answer without it."
        try:
            results = await asyncio.wait_for(
                backend.search(query, sites=sites, num_results=bot.web_search_results),
                SEARCH_TIMEOUT,
            )
        except Exception as e:
            # The error's type only: the query is study data, and a provider's
            # error text can repeat it.
            logger.error("Web search failed: %s", type(e).__name__)
            return "The search failed. Answer without it."
        return format_results(results)

    return [AIFunction(web_search, name=TOOL_NAME, desc=DESCRIPTION)]
