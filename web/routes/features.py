"""機能設定の索引ページ（12 画面への入口）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from web.auth import Session
from web.deps import WebDeps

# 機能設定の画面を目的別にまとめる（並びは `_feature_tabs.html` と同じ）。
# 画面の追加・改名をしたら、この表と `web/README.md`・`SPEC.md` 9.8 も同じ PR で更新する。
FEATURE_GROUPS: tuple[tuple[str, tuple[dict[str, str], ...]], ...] = (
    (
        "モデレーションと安全",
        (
            {
                "key": "logging",
                "icon": "🗂️",
                "label": "詳細監査ログ",
                "desc": "削除・編集・参加・処罰を非公開チャンネルへ記録します。",
            },
            {
                "key": "filter",
                "icon": "🚫",
                "label": "NGワード",
                "desc": "単語・フレーズ・正規表現に一致する投稿を検知し、削除・Heat加算・警告を行います。Discord 純正 AutoMod への同期にも対応。",
            },
            {
                "key": "warn",
                "icon": "⚠️",
                "label": "警告ルール",
                "desc": "警告がたまったときの自動処置（タイムアウト・キック・BAN）を決めます。",
            },
            {
                "key": "radar",
                "icon": "📡",
                "label": "防衛レーダー",
                "desc": "新規参加者のリスクを根拠付きで採点し、確信度ごとの動作を決めます。",
            },
            {
                "key": "audit",
                "icon": "🔐",
                "label": "権限監査",
                "desc": "危険な権限の付与を 0〜100 点で診断し、改善提案を表示します（読み取り専用）。",
            },
            {
                "key": "verify",
                "icon": "✅",
                "label": "認証（Verify）",
                "desc": "認証パネルと、認証時に付ける・外すロールを設定します。",
            },
        ),
    ),
    (
        "エンゲージメント",
        (
            {
                "key": "levels",
                "icon": "🏆",
                "label": "レベル・XP",
                "desc": "XP の付与条件と、到達時に配る報酬ロールを設定します。",
            },
            {
                "key": "starboard",
                "icon": "⭐",
                "label": "スターボード",
                "desc": "スターを集めたメッセージの転載先と対象チャンネルを決めます。",
            },
            {
                "key": "suggestions",
                "icon": "📝",
                "label": "匿名目安箱",
                "desc": "匿名で投稿できる目安箱の投稿先チャンネルと、意見の一覧・対応ステータスを管理します。",
            },
            {
                "key": "sticky",
                "icon": "📌",
                "label": "固定メッセージ",
                "desc": "チャンネルの一番下に貼り直し続ける案内を登録します。",
            },
            {
                "key": "stickyroles",
                "icon": "🎭",
                "label": "スティッキーロール",
                "desc": "退出→再参加したメンバーに、許可したロールを自動で復元します。",
            },
            {
                "key": "tags",
                "icon": "🏷️",
                "label": "タグ",
                "desc": "サーバー共通の定型文・FAQ を登録・編集します。",
            },
            {
                "key": "autorespond",
                "icon": "💬",
                "label": "自動応答",
                "desc": "キーワードに一致した投稿へ、定型文を自動で返信します（既定 OFF・メンション無効）。",
            },
            {
                "key": "giveaway",
                "icon": "🎁",
                "label": "抽選",
                "desc": "抽選の開始・締切・再抽選を行います。",
            },
            {
                "key": "event",
                "icon": "📅",
                "label": "イベント募集",
                "desc": "参加ボタン付きのイベント募集（定員・キャンセル待ち・開始前リマインド）を投稿・管理します。",
            },
            {
                "key": "announce",
                "icon": "📢",
                "label": "定期アナウンス",
                "desc": "毎日・毎週の決まった時刻に投稿する文面を管理します。",
            },
            {
                "key": "invites",
                "icon": "📨",
                "label": "招待トラッカー",
                "desc": "誰の招待で参加したかを記録し、招待者ランキングと Fake・退出を集計します。",
            },
        ),
    ),
    (
        "運用",
        (
            {
                "key": "backup",
                "icon": "💾",
                "label": "バックアップ",
                "desc": "サーバー構成の保存と定期自動保存を設定します。",
            },
            {
                "key": "tempvoice",
                "icon": "🔊",
                "label": "自動ボイス",
                "desc": "参加すると自分の部屋ができるハブ VC を設定します。",
            },
            {
                "key": "counters",
                "icon": "📊",
                "label": "統計カウンター",
                "desc": "VC 名にメンバー数・オンライン数などを自動で表示します。",
            },
            {
                "key": "roles",
                "icon": "⏳",
                "label": "期限付きロール",
                "desc": "付与したロールに期限を付け、期限が来たら自動で剥離します。",
            },
        ),
    ),
)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    render = deps.render

    @router.get("/guilds/{guild_id}/features", response_class=HTMLResponse)
    async def features_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        groups: list[dict[str, Any]] = [
            {
                "title": title,
                "items": [
                    {**item, "path": f"/guilds/{guild_id}/{item['key']}", "active": item["key"] == "features"}
                    for item in items
                ],
            }
            for title, items in FEATURE_GROUPS
        ]
        return render(
            request,
            "features.html",
            session=session,
            guild=guild,
            active="features",
            groups=groups,
        )

    return router
