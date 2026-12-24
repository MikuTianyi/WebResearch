"""Explicitly enabled DeepSeek Fetch adapter. No chat or search request."""

import json
import os
import re
from urllib.parse import unquote

from ..evidence import public_query
from ..models import Page, ResearchError
from .transport import MAX_BODY, exchange, validate_url

_ENDPOINT = "https://api.deepseek.com/v1/tools/fetch"


class DeepSeekFetch:
    def __init__(self, *, key=None, transport=None):
        self._key = os.environ.get("DEEPSEEK_API_KEY", "") if key is None else key
        if not self._key:
            raise ResearchError("missing_fetch_key")
        if not re.fullmatch(r"[!-~]{1,1024}", self._key):
            raise ResearchError("invalid_fetch_key")
        self.transport = transport

    def fetch(self, url, *, context):
        target = validate_url(url).partition("#")[0]
        if context.state.get("fetch_paused"):
            return Page(reason="provider_paused")
        try:
            public_query(unquote(target))
        except ResearchError:
            return Page(reason="provider_private_url")
        content = title = ""

        def classify(response):
            nonlocal content, title
            if response.status in (401, 402, 403, 429):
                context.state["fetch_paused"] = True
            if response.status != 200:
                return "provider_error"
            if (
                len(response.body) > MAX_BODY
                or self._key.encode() in response.body
                or response.header("Content-Type").partition(";")[0].strip().lower()
                != "application/json"
                or response.header("Content-Encoding").strip().lower() not in ("", "identity")
            ):
                return "provider_malformed"
            try:
                data = json.loads(response.body.decode("utf8"))
                if not isinstance(data, dict) or not isinstance(data.get("content"), str):
                    return "provider_malformed"
                if data.get("url") and validate_url(data["url"]).partition("#")[0] != target:
                    return "provider_mismatch"
                text = data["content"]
                if self._key in text or len(text.encode()) > MAX_BODY:
                    return "provider_malformed"
                if not text.strip():
                    return "provider_empty"
                title = data.get("title") or ""
                if not isinstance(title, str) or self._key in title or len(title.encode()) > 8192:
                    return "provider_malformed"
                content = text
            except (ValueError, RecursionError):
                return "provider_malformed"
            return ""

        try:
            _, reason = exchange(
                self.transport,
                _ENDPOINT,
                route="https",
                context=context,
                accept="application/json",
                token=self._key,
                classify=classify,
                payload=json.dumps({"url": target}).encode(),
            )
        except ResearchError as e:
            if e.reason not in ("dns_busy", "dns_error", "non_public_address", "timeout"):
                raise
            reason = "provider_error"
        if reason:
            return Page(reason=reason)
        return Page(content, "text/plain", extractor_version="deepseek-fetch-v1", title=title)
