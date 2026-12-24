"""アンチスパム（個人単位の Heat 検知・分散スパム検知・一時スローモード・AI への委譲）。"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable

import discord
from discord.ext import commands

from cogs.ui import member_is_moderator
from services import antispam, detections, heat, moderation, slowmode, tuning
from services.guild_settings import GuildSettings, get_settings

from .base import AntiRaidBase
from .embeds import _alert_embed, _cross_spam_alert_embed
from .helpers import _message_webhook_id, _monotonic

logger = logging.getLogger(__name__)


class AntispamMixin(AntiRaidBase):
    """メッセージの受信・編集から個人検知と分散スパムを判定する。"""

    # -- アンチスパム -------------------------------------------------------
    def _can_manage_channel(self, channel: discord.abc.GuildChannel) -> bool:
        """そのチャンネルで `channel.edit()` できるか（チャンネル上書きを反映して判定する）。"""
        me = getattr(channel.guild, "me", None)
        if me is None:
            return False
        try:
            return bool(channel.permissions_for(me).manage_channels)
        except (AttributeError, TypeError):
            # 判定できない種類のチャンネルはギルド全体の権限で代用する。
            permissions = getattr(me, "guild_permissions", None)
            return bool(permissions and permissions.manage_channels)

    async def _guard_channel(self, channel: discord.abc.GuildChannel, settings: GuildSettings) -> str:
        """検知したチャンネルを一時スローモードにする。実行したこと（又はできなかった理由）を返す。

        元の秒数は API から取り直した最新値で保存し、一定時間後に自動で戻す。
        ドライラン中・権限不足・クールダウン中は変更せず、その旨を返して通知だけにとどめる。
        """
        seconds = tuning.CROSS_SPAM_SLOWMODE_SECONDS
        if settings.dry_run:
            return f"処置せずログのみ（本番なら {seconds} 秒の一時スローモード）"
        if not isinstance(channel, discord.TextChannel):
            return "テキストチャンネル以外なのでスローモードは変更せず通知のみ"
        if not self._can_manage_channel(channel):
            return "Bot にチャンネル管理権限がないため通知のみ"
        try:
            # キャッシュの値は古いことがある（モデレーターが直前に変えた・編集直後の遅延）。
            # 適用前にも API から最新の状態を取り、その値で「触ってよいか」と元の秒数を決める
            # （古い 0 秒を保存すると、あとで 30 秒の設定を 0 秒へ戻してしまう）。
            fresh = await self.bot.fetch_channel(channel.id)
        except (discord.Forbidden, discord.NotFound):
            return "最新の状態を取得できないためスローモードは変更せず通知のみ"
        except (discord.HTTPException, OSError):
            logger.warning("最新のスローモードを取得できないため変更を見送ります channel=%s", channel.id)
            return "最新の状態を取得できなかったためスローモードは変更せず通知のみ"
        if not isinstance(fresh, discord.TextChannel):
            return "テキストチャンネル以外なのでスローモードは変更せず通知のみ"
        if not self._can_manage_channel(fresh):
            return "Bot にチャンネル管理権限がないため通知のみ"
        original = max(0, int(getattr(fresh, "slowmode_delay", 0) or 0))
        if original >= seconds:
            # すでに同じかそれ以上に遅い。元の値を壊さないよう触らない。
            return f"すでにスローモード {original} 秒のため変更なし"
        guard = await slowmode.begin(
            self.bot.db,
            guild_id=channel.guild.id,
            channel_id=channel.id,
            original_delay=original,
            applied_delay=seconds,
        )
        if guard is None:
            return "一時スローモードはクールダウン中（又は発動中）のため通知のみ"
        try:
            await fresh.edit(slowmode_delay=seconds, reason="荒らし対策: 分散スパム（クロスユーザー連投）")
        except discord.HTTPException:
            # 設定できなかったら復元待ちを残さない（後で元の値へ戻す必要がない）。
            await slowmode.finish(self.bot.db, channel.id)
            logger.warning("一時スローモードを設定できませんでした channel=%s", channel.id)
            return "スローモードを設定できませんでした（通知のみ）"
        minutes = max(1, tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS // 60)
        return f"{seconds} 秒のスローモードを一時設定（{minutes} 分後に元の {original} 秒へ自動復元）"

    async def _handle_cross_spam(
        self,
        message: discord.Message,
        settings: GuildSettings,
        now: float,
        own_invite_codes: set[str],
        *,
        history: tuple[antispam.ChannelPost, ...] = (),
        include_invites: bool = True,
    ) -> bool:
        """チャンネル直近の投稿から分散スパムを検知し、Heat 加算・通知・一時スローモードを行う。

        件数だけでは発火させない（`antispam.detect_cross_spam` が類似又は同じリンクで
        つながった投稿だけをクラスタとして返す）。Heat はそのクラスタの投稿者にだけ付け、
        同じ時間帯に普通に会話していた人には付けない。
        戻り値は「分散スパムとして扱った（AI 判定へ回さない）」かどうか。
        """
        assert message.guild is not None
        channel = message.channel
        if not isinstance(channel, (discord.abc.GuildChannel, discord.Thread)):
            return False
        channel_key = (message.guild.id, channel.id)
        cluster = antispam.detect_cross_spam(
            list(history),
            author_id=message.author.id,
            content=message.content,
            now=now,
            own_invite_codes=own_invite_codes,
            include_invites=include_invites,
        )
        if cluster is None:
            return False

        # クラスタの判定は投稿の到着時刻（now）で行い、「どのくらい前に加算したか」の
        # クールダウンだけは実際に処理した時刻で測る（招待一覧の取得等で待たされた場合に、
        # 加算の間隔を短く見て二重に加算しないため）。
        processed_at = _monotonic()
        # 同じ顔ぶれのクラスタで、短時間に何度も通知・加算を繰り返さない。
        # 別の顔ぶれのクラスタが交互に来ても、それぞれのクールダウンを保つ。
        alert_key = (*channel_key, frozenset(cluster.author_ids))
        previous = self._cross_alert.get(alert_key)
        if previous is not None and processed_at - previous < tuning.CROSS_SPAM_CLUSTER_COOLDOWN_SECONDS:
            return True
        self._cross_alert[alert_key] = processed_at

        weight = antispam.total_weight([antispam.Signal("cross_spam")], heat.weights_for(settings.overrides))
        added: dict[int, float] = {}
        queued: list[int] = []
        for user_id in cluster.author_ids:
            heat_key = (message.guild.id, user_id)
            if heat_key in self._pending_local:
                # その人の個人単位の判定が終わるまで加算を後回しにする（処置段階を押し上げない）。
                # クールダウン中の人・すでに積んでいる人は「加算待ち」に数えない
                # （通知で実際には加算されない人を待ちとして見せない）。
                last_heat = self._cross_heat.get(heat_key)
                if last_heat is not None and processed_at - last_heat < tuning.CROSS_SPAM_CLUSTER_COOLDOWN_SECONDS:
                    continue
                if heat_key not in self._deferred_cross:
                    self._deferred_cross[heat_key] = (weight, message.channel.id)
                    queued.append(user_id)
                continue
            try:
                total_heat = await self._add_cross_heat(
                    message,
                    settings,
                    user_id,
                    weight,
                    processed_at,
                    channel_id=message.channel.id,
                    message_id=message.id if user_id == message.author.id else None,
                )
            except Exception:
                # 1 人の加算失敗でクラスタ全体の加算・スローモード・通知を止めない
                # （`_add_cross_heat` は自分のクールダウン予約を戻すので、次の検知で再試行できる）。
                logger.exception("分散スパムの Heat を加算できませんでした guild=%s user=%s", message.guild.id, user_id)
                continue
            if total_heat is not None:
                added[user_id] = total_heat

        slowmode_result = (
            await self._guard_channel(channel, settings)
            if isinstance(channel, discord.abc.GuildChannel)
            else "テキストチャンネル以外なのでスローモードは変更せず通知のみ"
        )
        embed = _cross_spam_alert_embed(
            cluster=cluster,
            channel=channel,
            added_heat=added,
            queued=tuple(queued),
            dry_run=settings.dry_run,
            slowmode_result=slowmode_result,
        )
        await self._send_notice(message.guild, settings, embed)
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        # 自 Bot の投稿は何もしない（Bot 自身の通知で再帰しない）。
        if self.bot.user is not None and message.author.id == self.bot.user.id:
            return
        # 外部 Bot・Webhook の投稿は、荒らしの強いシグナルだけを別経路で監視する。
        if message.author.bot or _message_webhook_id(message) is not None:
            await self._guard_external_message(message)
            return
        if not isinstance(message.author, discord.Member):
            return
        settings = await get_settings(self.bot.db, message.guild.id)
        exempt = settings.exempt_role_set
        if exempt and any(role.id in exempt for role in message.author.roles):
            return
        if member_is_moderator(message.author, settings):
            return

        key = (message.guild.id, message.author.id)
        history = self._recent[key]
        now = time.monotonic()
        # 個人単位の判定が終わるまでは「判定中」として登録する（履歴に載せる前に行い、
        # 別のハンドラが先にクラスタの Heat を加算して処置段階を押し上げないようにする）。
        self._pending_local[key] = self._pending_local.get(key, 0) + 1

        released = False

        async def release() -> None:
            """「判定中」を 1 つ解除する（最後の 1 つなら後回しにした加算を反映する）。

            何度呼ばれても 1 回だけ効く（個人単位の判定直後と、例外時の後始末の両方から
            呼ばれるため。2 回目で別の投稿の「判定中」を消してしまわないようにする）。
            """
            nonlocal released
            if released:
                return
            released = True
            remaining = self._pending_local.get(key, 1) - 1
            if remaining > 0:
                self._pending_local[key] = remaining
                return
            self._pending_local.pop(key, None)
            await self._flush_deferred_cross(message, settings, key)

        try:
            await self._process_message(message, settings, key, history, now, on_local_done=release)
        finally:
            if not released:
                # 判定の途中で失敗しても「判定中」を残さない。
                await release()

    async def _process_message(
        self,
        message: discord.Message,
        settings: GuildSettings,
        key: tuple[int, int],
        history: deque[tuple[float, str]],
        now: float,
        *,
        on_local_done: Callable[[], Awaitable[None]],
    ) -> None:
        """1 投稿分の判定。個人単位の判定が終わった時点で「判定中」を解除する。

        「判定中」のあいだは他のハンドラがこの投稿者へクラスタの Heat を加算しない。
        ゆっくりした後続処理（通知・スローモード・AI 判定）まで待たせないよう、
        個人単位の判定が終わったらすぐ解除する。
        """
        # NGワードフィルタ: フィルタが OFF・除外対象・一致なしなら "none" で、このまま下へ進む。
        # 一致しても、全体ドライラン中・削除のみのとき（"continue"）は投稿を履歴と時間窓に残し、
        # スパムシグナルがあれば Heat 加算などへ続ける。Heat 加算・警告の実処置をしたとき
        # （"stop"）だけ、同じ投稿で処置を重ねないようスパム判定を打ち切る（履歴・時間窓には残す）。
        ngword_result = await self._ngword_review(message, settings)
        if ngword_result == "stop":
            assert message.guild is not None
            channel_posts = self._channel_recent[(message.guild.id, message.channel.id)]
            channel_posts.append(
                antispam.ChannelPost(author_id=message.author.id, content=message.content, timestamp=now)
            )
            history.append((now, message.content))
            # 「判定中」の解除（後回しにした分散スパムの加算を含む）。呼び出し側の finally でも
            # 呼ばれるが冪等なので、ここで明示的に呼んでおく。
            await on_local_done()
            return
        # チャンネル履歴は待ち合わせの前に記録する（後から届いた投稿を先に処理したときに、
        # 時刻の順序と時間窓がずれないように）。自分の投稿は判定で同じ投稿者として除外される。
        assert message.guild is not None
        channel_posts = self._channel_recent[(message.guild.id, message.channel.id)]
        channel_posts.append(antispam.ChannelPost(author_id=message.author.id, content=message.content, timestamp=now))
        # 待ち合わせの間に履歴が押し出されても取りこぼさないよう、その時点の写しを渡す。
        channel_snapshot = tuple(channel_posts)
        own_invite_codes, invites_verified = await self._own_invite_codes(message.guild)
        signals = antispam.detect_signals(
            message.content,
            mention_count=len(message.mentions) + len(message.role_mentions),
            everyone=message.mention_everyone,
            own_invite_codes=own_invite_codes,
        )
        rapid = antispam.detect_rapid([stamp for stamp, _ in history] + [now], now)
        if rapid is not None:
            signals.append(rapid)
        similar = antispam.detect_similar([content for _, content in history], message.content)
        if similar is not None:
            signals.append(similar)
        history.append((now, message.content))

        # 個人単位の判定を先に確定させる（分散スパムの Heat が同じ投稿の処置段階を
        # 押し上げないように、処置を決めた後にクラスタを見る）。
        try:
            if signals:
                await self._handle_local_signals(message, settings, key, signals)
        finally:
            await on_local_done()

        # 複数人の分散スパム（クロスユーザー連投）。個人単位のシグナルが無くても、
        # チャンネル内で別ユーザーの投稿と類似又は同じリンクでつながれば検知する。
        clustered = await self._handle_cross_spam(
            message, settings, now, own_invite_codes, history=channel_snapshot, include_invites=invites_verified
        )
        if signals:
            return

        # ローカルでも分散スパムでも検知しなかった投稿だけを AI へ回す。
        # NGワードに一致した投稿（delete・ドライランで通常のスパム判定へ続けたもの）は、
        # 削除済みの可能性があるので AI 判定へは回さない。
        if not clustered and ngword_result == "none":
            await self._ai_review(message, settings)

    async def _add_cross_heat(
        self,
        message: discord.Message,
        settings: GuildSettings,
        user_id: int,
        weight: float,
        now: float,
        *,
        channel_id: int,
        message_id: int | None = None,
    ) -> float | None:
        """分散スパムの Heat を 1 人分加算し、検知として記録する（クールダウン中は None）。

        `now` は加算を実際に処理した時刻（`time.monotonic()`）を渡す。投稿の到着時刻を
        渡すと、処理が遅れたときに実際の加算間隔より短い間隔で再加算してしまう。
        """
        assert message.guild is not None
        heat_key = (message.guild.id, user_id)
        last_heat = self._cross_heat.get(heat_key)
        if last_heat is not None and now - last_heat < tuning.CROSS_SPAM_CLUSTER_COOLDOWN_SECONDS:
            return None
        # 先にクールダウンを予約して、同時に来た別のクラスタと二重に加算しないようにする。
        self._cross_heat[heat_key] = now
        try:
            total_heat, _stage = await heat.register_violation(
                self.bot.db,
                message.guild.id,
                user_id,
                weight,
                preset=settings.preset,
                overrides=settings.overrides,
            )
        except Exception:
            # 加算そのものが失敗したときだけ予約を取り消す（自分が入れた予約のときだけ。
            # 別の呼び出しが新しい予約を入れていれば、そちらを消さない）。
            if self._cross_heat.get(heat_key) == now:
                if last_heat is None:
                    self._cross_heat.pop(heat_key, None)
                else:
                    self._cross_heat[heat_key] = last_heat
            raise
        try:
            await detections.record(
                self.bot.db,
                guild_id=message.guild.id,
                user_id=user_id,
                rule="cross_spam",
                heat=total_heat,
                action="log_only" if settings.dry_run else "cross_spam_alert",
                dry_run=settings.dry_run,
                channel_id=channel_id,
                message_id=message_id,
            )
        except Exception:
            # Heat は加算済みなので、クールダウンは残したまま記録の失敗だけログに残す。
            logger.exception("分散スパムの検知を記録できませんでした guild=%s user=%s", message.guild.id, user_id)
        return total_heat

    async def _handle_local_signals(
        self,
        message: discord.Message,
        settings: GuildSettings,
        key: tuple[int, int],
        signals: list[antispam.Signal],
    ) -> None:
        """1 投稿分のシグナルから Heat を加算し、段階的処置・記録・通知を行う。"""
        await self._apply_local_signals(message, settings, key, signals)

    async def _flush_deferred_cross(
        self, message: discord.Message, settings: GuildSettings, key: tuple[int, int]
    ) -> None:
        """後回しにした分散スパムの Heat を、個人単位の判定が終わった後に加算する。"""
        deferred = self._deferred_cross.pop(key, None)
        if deferred is None:
            return
        weight, channel_id = deferred
        try:
            await self._add_cross_heat(message, settings, key[1], weight, time.monotonic(), channel_id=channel_id)
        except Exception:
            # 後回し分の記録に失敗しても、現在の投稿の判定（クラスタ・AI）は続ける。
            logger.exception("後回しにした分散スパムの Heat を記録できませんでした guild=%s user=%s", key[0], key[1])

    async def _apply_local_signals(
        self,
        message: discord.Message,
        settings: GuildSettings,
        key: tuple[int, int],
        signals: list[antispam.Signal],
    ) -> None:
        assert message.guild is not None
        assert isinstance(message.author, discord.Member)
        weights = heat.weights_for(settings.overrides)
        total_heat, stage = await heat.register_violation(
            self.bot.db,
            message.guild.id,
            message.author.id,
            antispam.total_weight(signals, weights),
            preset=settings.preset,
            overrides=settings.overrides,
        )
        if stage is heat.Stage.NONE:
            self._last_stage.pop(key, None)
            return

        # 初回違反で BAN まで飛ばないよう、過去の処置履歴を確認して安全側に丸める。
        prior = await moderation.enforced_actions(self.bot.db, message.guild.id, message.author.id)
        stage = heat.effective_stage(stage, prior)
        # 隔離ロール未設定のサーバーではタイムアウトまでに留める（SPEC 9.5 Step 4）。
        stage = heat.cap_stage(stage, quarantine_available=bool(settings.quarantine_role_id))

        action = str(stage)
        applied = True
        if not settings.dry_run:
            applied_action = await self._apply_action(
                message,
                message.author,
                settings,
                stage,
                rule=antispam.combine_rule(signals),
                detail=" / ".join(signal.detail for signal in signals if signal.detail),
            )
            # 隔離がタイムアウトで代用された場合も、実際の処置で記録・通知する。
            action = applied_action or "failed"
            applied = applied_action is not None

        detection_id = await detections.record(
            self.bot.db,
            guild_id=message.guild.id,
            user_id=message.author.id,
            rule=antispam.combine_rule(signals),
            heat=total_heat,
            action=action,
            dry_run=settings.dry_run,
            channel_id=message.channel.id,
            message_id=message.id,
        )

        previous_stage = self._last_stage.get(key)
        self._last_stage[key] = action
        if previous_stage == action:
            return
        embed = _alert_embed(
            message.author,
            rule=antispam.combine_rule(signals),
            total_heat=total_heat,
            # 隔離がタイムアウトで代用された場合は、実際の処置を表示する。
            stage=action if applied else str(stage),
            dry_run=settings.dry_run,
            detail=" / ".join(signal.detail for signal in signals if signal.detail),
            action_result="" if applied else "処置に失敗しました（未処置）",
        )
        await self._send_alert(
            message.guild,
            settings,
            embed,
            {
                "detection_id": detection_id,
                "user_id": message.author.id,
                "stage": action,
                "channel_id": message.channel.id,
            },
        )
