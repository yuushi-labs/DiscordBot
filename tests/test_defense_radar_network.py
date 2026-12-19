"""サーバー防衛レーダー 第 2 弾 Phase A（ローカル擬似ネットワーク検証）テスト。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services import defense_radar_network as net
from services.database import Database


async def test_defaults_are_opt_out(db: Database):
    """受信・送信ともに既定 OFF で、未同意時は送信拒否・採点 0 点。"""
    settings = await net.get_settings(db, 1001)
    assert settings.subscribe_enabled is False
    assert settings.publish_enabled is False
    assert settings.max_external_points == net.DEFAULT_MAX_EXTERNAL_POINTS
    assert settings.min_corroboration_guilds == net.DEFAULT_MIN_CORROBORATION_GUILDS

    with pytest.raises(PermissionError):
        await net.publish_signal(
            db,
            1001,
            500,
            actor_id=99,
            category=net.CATEGORY_SPAM_BURST,
            severity=2,
        )

    score = await net.score_user(db, 1001, 500)
    assert score.subscribed is False
    assert score.points == 0


async def test_publish_hash_minimization_and_idempotency(db: Database):
    """生ギルド ID を保存せずハッシュ化し、同一時間窓の重複報告を冪等集約する。"""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    await net.update_settings(db, 10, actor_id=1, publish_enabled=True, now=now)

    first = await net.publish_signal(
        db,
        10,
        42,
        actor_id=1,
        category=net.CATEGORY_RAID_JOIN,
        severity=1,
        confidence=0.6,
        now=now,
    )
    second = await net.publish_signal(
        db,
        10,
        42,
        actor_id=1,
        category=net.CATEGORY_RAID_JOIN,
        severity=2,
        confidence=0.9,
        now=now + timedelta(hours=1),
    )

    assert second.id == first.id
    assert second.severity == 2
    assert second.confidence == pytest.approx(0.9)
    assert second.source_hash == net.hash_source_guild(10)
    assert second.source_hash != "10"


async def test_single_guild_cap_and_multi_guild_corroboration(db: Database):
    """1 サーバー単独は 10 点上限、複数サーバー確認時は全体上限 25 点まで加算。"""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    await net.update_settings(db, 1, actor_id=1, publish_enabled=True, now=now)
    await net.update_settings(db, 2, actor_id=2, publish_enabled=True, now=now)
    await net.update_settings(db, 3, actor_id=3, publish_enabled=True, now=now)
    await net.update_settings(db, 99, actor_id=99, subscribe_enabled=True, now=now)

    # ギルド 1 単独で 2 カテゴリ・高重大度を送信しても 10 点まで。
    await net.publish_signal(
        db, 1, 777, actor_id=1, category=net.CATEGORY_RAID_JOIN, severity=3, confidence=1.0, now=now
    )
    await net.publish_signal(
        db, 1, 777, actor_id=1, category=net.CATEGORY_PHISHING_LINK, severity=3, confidence=1.0, now=now
    )
    single_score = await net.score_user(db, 99, 777, now=now)
    assert single_score.distinct_sources == 1
    assert single_score.corroborated is False
    assert single_score.capped_by_single_source is True
    assert single_score.points == net.SINGLE_GUILD_CAP

    # ギルド 2・3 からも確認されると、全体上限（25 点）で頭打ち。
    await net.publish_signal(
        db, 2, 777, actor_id=2, category=net.CATEGORY_SPAM_BURST, severity=3, confidence=1.0, now=now
    )
    await net.publish_signal(
        db, 3, 777, actor_id=3, category=net.CATEGORY_BAN_EVASION, severity=3, confidence=1.0, now=now
    )
    multi_score = await net.score_user(db, 99, 777, now=now)
    assert multi_score.distinct_sources == 3
    assert multi_score.corroborated is True
    assert multi_score.capped_by_single_source is False
    assert multi_score.capped_by_max is True
    assert multi_score.points == net.DEFAULT_MAX_EXTERNAL_POINTS


async def test_time_decay_and_ttl_expiry(db: Database):
    """24 時間以内は減衰なし、7 日で 0.25 倍に減衰し、TTL 超過後は 0 点・expired 遷移。"""
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    await net.update_settings(db, 1, actor_id=1, publish_enabled=True, now=t0)
    await net.update_settings(db, 2, actor_id=2, subscribe_enabled=True, now=t0)

    await net.publish_signal(
        db, 1, 888, actor_id=1, category=net.CATEGORY_SPAM_BURST, severity=2, confidence=1.0, now=t0
    )

    s_now = await net.score_user(db, 2, 888, now=t0 + timedelta(hours=12))
    assert s_now.points == 8

    s_7d = await net.score_user(db, 2, 888, now=t0 + timedelta(days=7))
    assert s_7d.points == 2

    # severity=2 の TTL は 14 日
    s_expired = await net.score_user(db, 2, 888, now=t0 + timedelta(days=15))
    assert s_expired.points == 0
    assert s_expired.active_signals == ()

    changed = await net.expire_stale_signals(db, now=t0 + timedelta(days=15))
    assert changed == 1


async def test_retract_ownership_and_appeal_freeze_lifecycle(db: Database):
    """他ギルドの撤回を拒否し、異議申立ては即時凍結（0 点）→容認/却下を正しく処理。"""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    await net.update_settings(db, 10, actor_id=10, publish_enabled=True, now=now)
    await net.update_settings(db, 20, actor_id=20, publish_enabled=True, now=now)
    await net.update_settings(db, 30, actor_id=30, subscribe_enabled=True, now=now)

    sig1 = await net.publish_signal(db, 10, 555, actor_id=10, category=net.CATEGORY_SPAM_BURST, severity=2, now=now)
    sig2 = await net.publish_signal(db, 20, 555, actor_id=20, category=net.CATEGORY_RAID_JOIN, severity=2, now=now)

    # 他ギルドからの撤回は禁止
    with pytest.raises(PermissionError):
        await net.retract_signal(db, 20, sig1.id, actor_id=20, now=now)

    # 異議申立てで即時 disputed（0 点扱い）
    appeal = await net.submit_appeal(db, sig1.id, submitted_by=555, reason="誤認です", guild_id=30, now=now)
    frozen = await net.score_user(db, 30, 555, now=now)
    assert frozen.disputed_count == 1
    assert frozen.points == 8  # sig2 のみ有効

    # 他ギルドからの異議裁定は禁止
    with pytest.raises(PermissionError):
        await net.resolve_appeal(db, appeal.id, resolved_by=999, accept=False, note="不正裁定", guild_id=30, now=now)

    # 却下なら未期限切れの sig1 が active に戻る（発信元ギルド 10 のみ裁定可）
    rejected = await net.resolve_appeal(
        db, appeal.id, resolved_by=999, accept=False, note="根拠確認", guild_id=10, now=now
    )
    assert rejected.status == net.APPEAL_REJECTED
    restored = await net.score_user(db, 30, 555, now=now)
    assert restored.disputed_count == 0
    assert restored.points == 16

    # 再度異議申立て→容認なら retracted へ
    appeal2 = await net.submit_appeal(db, sig1.id, submitted_by=555, reason="再審査希望", guild_id=30, now=now)
    accepted = await net.resolve_appeal(db, appeal2.id, resolved_by=999, accept=True, note="解除", guild_id=10, now=now)
    assert accepted.status == net.APPEAL_ACCEPTED

    # sig2 は発信元 20 が撤回すると 0 点に
    retracted = await net.retract_signal(db, 20, sig2.id, actor_id=20, reason="誤検知", now=now)
    assert retracted.status == net.STATUS_RETRACTED
    after = await net.score_user(db, 30, 555, now=now)
    assert after.points == 0

    logs_30 = await net.list_audit_logs(db, 30)
    assert len(logs_30) >= 2
    logs_10 = await net.list_audit_logs(db, 10)
    assert any(log.action == "signal_published" for log in logs_10)


async def test_edge_cases_security_and_idempotency(db: Database):
    """厳密 bool・self-report 除外・min_corroboration_guilds 上限・opt-out 失効・二重裁定防止・half-up 丸め。"""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    # 文字列 "false" / "0" は拒否
    with pytest.raises(ValueError):
        await net.update_settings(db, 1, actor_id=1, subscribe_enabled="false", now=now)  # type: ignore[arg-type]

    # ギルド 1 は受信・送信両方 ON（min_corroboration_guilds=3）、ギルド 2・3 は送信 ON
    await net.update_settings(
        db, 1, actor_id=1, subscribe_enabled=True, publish_enabled=True, min_corroboration_guilds=3, now=now
    )
    await net.update_settings(db, 2, actor_id=2, publish_enabled=True, now=now)
    await net.update_settings(db, 3, actor_id=3, publish_enabled=True, now=now)

    # 自ギルド 1 の報告は自ギルドの採点に混ざらない
    s1 = await net.publish_signal(db, 1, 900, actor_id=1, category=net.CATEGORY_SPAM_BURST, severity=3, now=now)
    await net.publish_signal(db, 2, 900, actor_id=2, category=net.CATEGORY_RAID_JOIN, severity=3, now=now)
    await net.publish_signal(db, 3, 900, actor_id=3, category=net.CATEGORY_PHISHING_LINK, severity=3, now=now)

    score = await net.score_user(db, 1, 900, now=now)
    assert score.distinct_sources == 2  # ギルド 1 自身は除外される
    assert score.corroborated is False  # min_corroboration_guilds=3 未満
    assert score.capped_by_single_source is True
    assert score.points == net.SINGLE_GUILD_CAP

    # 送信 OFF にすると既発信のシグナルが即 retracted になる
    await net.update_settings(db, 1, actor_id=1, publish_enabled=False, now=now)
    refreshed = await net.list_signals(db, user_id=900, include_expired=True)
    by_id = {s.id: s for s in refreshed}
    assert by_id[s1.id].status == net.STATUS_RETRACTED

    # 2 つの未処理異議がある場合、片方を却下しても凍結解除しない
    sig2 = await net.publish_signal(db, 2, 901, actor_id=2, category=net.CATEGORY_SPAM_BURST, severity=2, now=now)
    a1 = await net.submit_appeal(db, sig2.id, submitted_by=901, reason="理由1", guild_id=1, now=now)
    # 同一ユーザーの重複未処理申立ては拒否
    with pytest.raises(ValueError):
        await net.submit_appeal(db, sig2.id, submitted_by=901, reason="重複", guild_id=1, now=now)
    a2 = await net.submit_appeal(db, sig2.id, submitted_by=902, reason="理由2", guild_id=1, now=now)
    await net.resolve_appeal(db, a1.id, resolved_by=99, accept=False, guild_id=2, now=now)
    # 裁定済みの再裁定は拒否
    with pytest.raises(ValueError):
        await net.resolve_appeal(db, a1.id, resolved_by=99, accept=True, guild_id=2, now=now)
    still_frozen = await net.score_user(db, 1, 901, now=now)
    assert still_frozen.disputed_count == 1
    assert still_frozen.points == 0
    await net.resolve_appeal(db, a2.id, resolved_by=99, accept=False, guild_id=2, now=now)
    unfrozen = await net.score_user(db, 1, 901, now=now)
    assert unfrozen.disputed_count == 0
    assert unfrozen.points == 8

    # half-up 丸め: 8 * 0.25 * 0.25 = 0.5 -> 1 点（round() の 0 点ではない。sev=2 は TTL 14 日）
    t0 = now - timedelta(days=7)
    await net.publish_signal(
        db, 2, 903, actor_id=2, category=net.CATEGORY_SPAM_BURST, severity=2, confidence=0.25, now=t0
    )
    half_score = await net.score_user(db, 1, 903, now=now)
    assert half_score.points == 1
