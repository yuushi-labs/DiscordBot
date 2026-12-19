"""ギルド設定と登録の短いキャッシュ（毎メッセージの DB 読み取りを避ける）。"""

from __future__ import annotations

import time

from services import sticky as sticky_service

from .base import StickyBase
from .constants import CONFIG_TTL_SECONDS


class CacheMixin(StickyBase):
    """ギルド単位のキャッシュ（破棄した世代を進め、古い読み取りの書き戻しを防ぐ）。"""

    def forget_guild(self, guild_id: int) -> None:
        # 破棄したあとに「破棄前に始まった読み取り」が古い値を書き戻さないよう、世代を進める。
        self._cache.pop(guild_id, None)
        self._cache_epoch[guild_id] = self._cache_epoch.get(guild_id, 0) + 1

    async def _guild_state(self, guild_id: int, *, fresh: bool = False) -> sticky_service.GuildStickies:
        now = time.monotonic()
        if not fresh:
            cached = self._cache.get(guild_id)
            if cached is not None and cached[1] > now:
                return cached[0]
        epoch = self._cache_epoch.get(guild_id, 0)
        state = await sticky_service.load_guild(self.bot.db, guild_id)
        if self._cache_epoch.get(guild_id, 0) == epoch:
            self._cache[guild_id] = (state, now + CONFIG_TTL_SECONDS)
        return state
