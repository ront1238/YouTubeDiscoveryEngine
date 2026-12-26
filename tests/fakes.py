from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable

from discovery.collector.youtube_api import SearchPage


class FakeClient:
    """In-memory YouTubeClient double with quota callback support.

    search_pages maps a query phrase to a list of SearchPage/Exception objects
    returned on successive calls. videos/channels are mappings returned by
    get_videos/get_channels, optionally filtered through callables.
    """

    api_key = "test-secret-key"

    def __init__(
        self,
        *,
        search_pages: dict[str, list[object]] | None = None,
        videos: dict[str, dict] | None = None,
        channels: dict[str, dict] | None = None,
        search_fn: Callable | None = None,
        videos_fn: Callable | None = None,
        channels_fn: Callable | None = None,
    ) -> None:
        self.search_pages = search_pages or {}
        self.videos = videos or {}
        self.channels = channels or {}
        self.search_fn = search_fn
        self.videos_fn = videos_fn
        self.channels_fn = channels_fn
        self.on_request = None
        self.search_calls: list[dict] = []
        self.video_calls: list[list[str]] = []
        self.channel_calls: list[list[str]] = []
        self.api_calls: list[str] = []
        self._search_counts: dict[str, int] = defaultdict(int)

    def close(self) -> None:
        return None

    def _before(self, method: str) -> None:
        if self.on_request is not None:
            self.on_request(method)
        self.api_calls.append(method)

    def search_videos(self, query, published_after=None, max_results=25, **kwargs):
        self._before("search.list")
        call = {
            "query": query,
            "published_after": published_after,
            "max_results": max_results,
            **kwargs,
        }
        self.search_calls.append(call)
        if self.search_fn is not None:
            return self.search_fn(query, published_after, max_results, **kwargs)
        pages = self.search_pages.get(query, [])
        index = self._search_counts[query]
        self._search_counts[query] += 1
        if index >= len(pages):
            return SearchPage(items=[], next_page_token=None)
        entry = pages[index]
        if isinstance(entry, BaseException):
            raise entry
        if callable(entry) and not isinstance(entry, SearchPage):
            return entry(call)
        return entry

    def get_videos(self, video_ids):
        batch = list(video_ids)
        self._before("videos.list")
        self.video_calls.append(batch)
        if self.videos_fn is not None:
            return self.videos_fn(batch)
        return [self.videos[video_id] for video_id in batch if video_id in self.videos]

    def get_channels(self, channel_ids):
        batch = list(channel_ids)
        self._before("channels.list")
        self.channel_calls.append(batch)
        if self.channels_fn is not None:
            return self.channels_fn(batch)
        return [self.channels[channel_id] for channel_id in batch if channel_id in self.channels]
