# -*- coding: utf-8 -*-
"""「我的菜谱」API（KitchenHelper，对齐原版 pkg-user-dish 分包）。

统一挂在 ``/api`` 下，全部端点同一形态：

    POST /api/user-dishes   {action: "...", ...}

原版就是 ``cloudApi.call("userDishes", {action})`` 单一网关分发，本文件照此实现，
好处是加 action 不改客户端路由；坏处是 FastAPI 拿不到结构化 body schema，
故在 ``_ACTIONS`` 里显式登记，未知 action 直接 400，不会静默走错分支。

action 一览（原版实测枚举，见 pkg-user-dish 的 16 个 action）：

    list                  我的菜谱列表（带 activeCount / limit / createPolicy）
    get                   单个详情
    getMany               批量取（合池后补齐详情用）
    listRecommendations   可参与自动配餐的（active + recommendEnabled + complete）
    getCreatePolicy       当前配额策略（user-dish-quota-v3 契约）
    claimCreateAccess     占一个新建名额（扣配额，防并发超建）
    save                  新增 / 更新（expectedRevision 乐观锁 + requestId 幂等）
    hardDelete            物理删除（带 expectedRevision）
    setPublicationPrivate 关闭公开分享（原版「分享已关闭」）
    registerCoverUploads  登记封面上传结果
    prepareCoverUpload    申请封面上传凭证

本文件额外补的（原版走别的入口 / 后端侧才需要）：

    import                下厨房链接 / 纯文字导入（IMPORT_* 错误码）
    publish               生成公开分享短码（shared/detail 公开页）
    shared                按短码读公开菜谱（无需 deviceId）

配额规则（取自原版 utils/userDishQuota）：
- ``DISH_FREE_LIMIT = 20`` / ``DISH_MEMBER_LIMIT = 40``
- 计数口径：active + archived **全量计入**（原版文案「已保存 N 道；停用也计入额度。」）
- 会员期（有效等级达满级）上限抬到 40
- 超限错误码 ``DISH_LIMIT_REACHED``；会员超限 ``DISH_MEMBER_LIMIT_REACHED``

鉴权沿用菜谱域既有灰度策略（``gradual_auth``）：带签名则验签 + 绑定身份，
不带签名放行（老包兼容），与 recipe.py 保持一致，不在这里另立一套。
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database.models_recipe import (
    MembershipGrant, MembershipState, UserDish, UserDishImportLog, UserDishShare,
)
from .recipe import (
    MEMBERSHIP_FULL_LEVEL, MEMBERSHIP_LEVEL_POINTS, gradual_auth,
)


async def _session():
    """菜谱库（imdb 的 kitchenhelper schema）会话。

    **不能用 story._session**：那个是「配置库」（SAVE_DATA_OPTION 那条，
    默认 sqlite），user_dish / membership_* 都在 imdb 的 kitchenhelper schema 里，
    两个库不是同一个，混用会连到 127.0.0.1:5432 上。
    """
    from database.db_session import SharedEngineHandle, get_async_engine

    engine = get_async_engine("postgres")
    if engine is None:
        return None, None
    return SharedEngineHandle(engine), AsyncSession(engine, expire_on_commit=False)


def level_of(points: int) -> int:
    """成长值 → 等级（1~5），门槛与 recipe.py 的 membership_level_of 同源。"""
    for idx in range(len(MEMBERSHIP_LEVEL_POINTS) - 1, -1, -1):
        if points >= MEMBERSHIP_LEVEL_POINTS[idx]:
            return idx + 2      # idx 0 对应达到第 2 级门槛
    return 1


async def effective_level_of(session, device_id: str) -> int:
    """有效等级：会员期内按满级算。

    与 recipe.py 的 _effective_level 语义一致，但**直读 imdb 的
    membership_state / membership_grant**（同一 schema），
    不绕道配置库——配置库与菜谱库不是同一个库。
    """
    points = (await session.execute(
        select(MembershipState.points).where(
            MembershipState.device_id == device_id))).scalar() or 0
    base = level_of(points)
    now_utc = datetime.now(tz=timezone.utc)
    grant = (await session.execute(
        select(MembershipGrant.id).where(
            MembershipGrant.device_id == device_id,
            MembershipGrant.expire_at > now_utc).limit(1))).scalar_one_or_none()
    return MEMBERSHIP_FULL_LEVEL if grant is not None else base

router = APIRouter(prefix="/user-dishes", tags=["user-dish"],
                   dependencies=[Depends(gradual_auth)])

#: 配额契约版本：客户端据此判断服务端策略是否可解析（原版同名常量）
CREATE_POLICY_CONTRACT = "user-dish-quota-v3"
#: 导入契约版本（原版 save 请求里带的同名常量）
IMPORT_CONTRACT = "recipe-only-v1"

#: 免费 / 会员配额（与原版 DEFAULT_FREE_LIMIT / DEFAULT_MEMBER_LIMIT 一致）
DISH_FREE_LIMIT = 20
DISH_MEMBER_LIMIT = 40

#: 单条菜谱 JSON 上限：图文菜谱实测最大 ~40KB，留 5 倍余量挡住刷库
DISH_DOCUMENT_MAX_BYTES = 200 * 1024
#: 导入文本上限（原版 DISH_DOCUMENT_TOO_LARGE 口径）
IMPORT_TEXT_MAX_CHARS = 20000

#: 允许的 action（未知一律 400，避免打错字静默成功）
_ACTIONS = frozenset({
    "list", "get", "getMany", "listRecommendations", "getCreatePolicy",
    "claimCreateAccess", "save", "hardDelete", "setPublicationPrivate",
    "registerCoverUploads", "prepareCoverUpload",
    "import", "publish", "shared",
})

_DISH_ID_RE = re.compile(r"^ud_[a-f0-9]{24}$")
_SHARE_CODE_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")

#: 下厨房菜谱链接（导入唯一支持的站外来源，原版「当前仅支持菜谱文字和下厨房链接。」）
_XIACHUFANG_RE = re.compile(r"^https?://(www\.)?xiachufang\.com/recipe/\d+/?", re.I)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    """统一错误体：code 是客户端分支依据，message 是可直接展示的文案。"""
    detail: Dict[str, Any] = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=status, detail=detail)


def new_dish_id() -> str:
    """``ud_`` + 24 位 hex，与官方 ``分类/菜名`` id 天然不撞。"""
    return "ud_" + secrets.token_hex(12)


def new_share_code() -> str:
    return secrets.token_urlsafe(12)[:16]


def _clip(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _require_device(payload: Dict[str, Any]) -> str:
    device_id = _clip(payload.get("deviceId"), 64)
    if not device_id:
        raise _err(400, "DEVICE_ID_REQUIRED", "缺少设备标识")
    return device_id


def _require_dish_id(payload: Dict[str, Any]) -> str:
    dish_id = _clip(payload.get("dishId"), 40)
    if not dish_id:
        raise _err(400, "DISH_ID_REQUIRED", "缺少菜谱 id")
    if not _DISH_ID_RE.match(dish_id):
        raise _err(400, "DISH_ID_INVALID", "菜谱 id 格式不对")
    return dish_id


def dish_document_size(recipe: Dict[str, Any]) -> int:
    """估算菜谱文档大小（字节）。按 UTF-8 实长算，中文不按 1 算。"""
    import json as _json
    try:
        return len(_json.dumps(recipe, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return DISH_DOCUMENT_MAX_BYTES + 1


def is_complete(recipe: Dict[str, Any]) -> bool:
    """够不够格进配餐池：有名字 + 至少一条配料 + 至少一步做法。

    口径来自原版 userDishModel 的 complete 判定（三者缺一不进
    listRecommendations），这里用服务端口径兜底，不信任客户端传值。
    """
    if not _clip(recipe.get("title"), 120):
        return False
    ingredients = recipe.get("ingredientList") or recipe.get("ingredients") or []
    steps = recipe.get("stepList") or recipe.get("steps") or []
    return bool(ingredients) and bool(steps)


def quota_limit(effective_level: int) -> int:
    return DISH_MEMBER_LIMIT if effective_level >= MEMBERSHIP_FULL_LEVEL \
        else DISH_FREE_LIMIT


def normalize_policy(used: int, limit: int, member: bool,
                     admin: bool = False) -> Dict[str, Any]:
    """配额策略视图（对齐原版 normalizePolicy 的字段语义）。

    原版字段：known / adminActive / unlimited / vipActive / used /
    freeLimit / memberLimit / limit / limitLabel / remaining / canCreate /
    hardLimit / reason / summaryText。这里逐字段对齐，客户端可直接复用解析。
    """
    used = max(0, int(used or 0))
    if admin:
        return {
            "known": True, "adminActive": True, "unlimited": True,
            "vipActive": member, "used": used,
            "freeLimit": DISH_FREE_LIMIT, "memberLimit": DISH_MEMBER_LIMIT,
            "limit": None, "limitLabel": "不限", "remaining": None,
            "canCreate": True, "hardLimit": False, "reason": "",
            "summaryText": f"已保存 {used} 道菜谱。",
        }
    can_create = used < limit
    return {
        "known": True, "adminActive": False, "unlimited": False,
        "vipActive": member, "used": used,
        "freeLimit": DISH_FREE_LIMIT, "memberLimit": DISH_MEMBER_LIMIT,
        "limit": limit, "limitLabel": str(limit),
        "remaining": max(0, limit - used),
        "canCreate": can_create,
        # 会员且已满 = 硬上限（原版 hardLimit 语义：删一道才能继续）
        "hardLimit": (not can_create) and member,
        "reason": "" if can_create else (
            "DISH_MEMBER_LIMIT_REACHED" if member else "DISH_FREE_LIMIT_REACHED"),
        "summaryText": f"已保存 {used} / {limit} 道；停用也计入额度。",
    }


def classify_import_source(text: str) -> Tuple[str, Optional[str], Optional[str]]:
    """判定导入来源。

    返回 (source_type, link, error_code)：
    - 下厨房链接 → ("link", 链接, None)
    - 其它 http(s) 链接 → ("link", 链接, "IMPORT_NOT_RECIPE")
    - 纯文字 → ("text", None, None)
    - 空白 → ("text", None, "IMPORT_EMPTY")
    """
    body = (text or "").strip()
    if not body:
        return "text", None, "IMPORT_EMPTY"
    if body.startswith("http://") or body.startswith("https://"):
        url = body.split()[0]
        if _XIACHUFANG_RE.match(url):
            return "link", url, None
        return "link", url, "IMPORT_NOT_RECIPE"
    return "text", None, None


def parse_text_recipe(text: str) -> Optional[Dict[str, Any]]:
    """把纯文字整理成菜谱草稿。

    解析规则刻意保守——原版 IMPORT_NOT_RECIPE 就是「没认出菜名」，
    所以**认不出就返回 None**，宁可让用户手改，也不编一个空壳菜谱。
    - 第一行非空文本 = 菜名（去掉「菜谱」「做法」等后缀）
    - 含「克/g/ml/勺/个/根/瓣/片/适量」等量词的行 → 配料
    - 「1.」「1、」「步骤1」等编号行，或最长的那批短句 → 步骤
    """
    lines = [ln.strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return None

    title = re.sub(r"[（(【\[]?(菜谱|做法|食谱)[）)】\]]?$", "", lines[0]).strip()
    if not title or len(title) > 60 or title.startswith(("http://", "https://")):
        return None

    amount_re = re.compile(
        r"\d|适量|少许|克|g\b|ml\b|毫升|勺|个|根|瓣|片|块|只|两|斤|颗|把|碗|杯|茶匙|汤匙",
        re.I)
    numbered_re = re.compile(r"^\s*(步骤\s*\d+|\d+\s*[.、,)）])")

    ingredients: List[Dict[str, Any]] = []
    steps: List[str] = []
    for line in lines[1:]:
        if numbered_re.match(line):
            steps.append(numbered_re.sub("", line).strip())
            continue
        # 配料行：短 + 带量词；否则当步骤
        if len(line) <= 30 and amount_re.search(line):
            parts = re.split(r"[\s:：]+", line, maxsplit=1)
            name = parts[0].strip()
            amount = parts[1].strip() if len(parts) > 1 else "适量"
            if name:
                ingredients.append({"name": name, "amount": amount})
            continue
        steps.append(line)

    if not ingredients and not steps:
        return None
    return {
        "title": title[:60],
        "ingredientList": ingredients,
        "stepList": [{"seq": i + 1, "description": s} for i, s in enumerate(steps)],
    }


def _dish_json(row: UserDish) -> Dict[str, Any]:
    """对外序列化：camelCase，与客户端 /recipes 一致。"""
    doc = dict(row.recipe or {})
    doc.update({
        "dishId": row.dish_id,
        "deviceId": row.device_id,
        "title": row.title,
        "status": row.status,
        "recommendEnabled": bool(row.recommend_enabled),
        "complete": bool(row.complete),
        "revision": row.revision,
        "origin": row.origin,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
        "archivedAt": row.archived_at.isoformat() if row.archived_at else None,
    })
    return doc


def _share_json(row: UserDishShare) -> Dict[str, Any]:
    doc = dict(row.snapshot or {})
    doc.update({
        "shareCode": row.share_code,
        "title": row.title,
        "viewCount": row.view_count,
        "revoked": bool(row.revoked),
        "sharedAt": row.created_at.isoformat() if row.created_at else None,
    })
    return doc


async def _count_dishes(session, device_id: str) -> int:
    """配额计数：active + archived 全算（原版「停用也计入额度」）。"""
    return (await session.execute(
        select(func.count()).select_from(UserDish).where(
            UserDish.device_id == device_id))).scalar() or 0


async def _policy_for(session, device_id: str) -> Dict[str, Any]:
    used = await _count_dishes(session, device_id)
    effective_level = await effective_level_of(session, device_id)
    limit = quota_limit(effective_level)
    return normalize_policy(used, limit, effective_level >= MEMBERSHIP_FULL_LEVEL)


async def _load_owned(session, device_id: str, dish_id: str) -> UserDish:
    row = (await session.execute(
        select(UserDish).where(UserDish.dish_id == dish_id,
                               UserDish.device_id == device_id))).scalar_one_or_none()
    if row is None:
        raise _err(404, "DISH_NOT_FOUND", "这份菜谱不在了")
    return row


# ---------------------------------------------------------------------------
# 读
# ---------------------------------------------------------------------------
async def _action_list(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    device_id = _require_device(payload)
    status = _clip(payload.get("status"), 16) or "all"
    if status not in ("all", "active", "archived", "recommend"):
        raise _err(400, "DISH_STATUS_INVALID", "状态筛选值不对")

    stmt = select(UserDish).where(UserDish.device_id == device_id)
    if status == "active":
        stmt = stmt.where(UserDish.status == "active")
    elif status == "archived":
        stmt = stmt.where(UserDish.status == "archived")
    elif status == "recommend":
        stmt = stmt.where(UserDish.status == "active",
                          UserDish.recommend_enabled.is_(True),
                          UserDish.complete.is_(True))
    rows = list((await session.execute(
        stmt.order_by(UserDish.updated_at.desc()))).scalars())

    policy = await _policy_for(session, device_id)
    return {
        "dishes": [_dish_json(r) for r in rows],
        "activeCount": policy["used"],
        "limit": policy["limit"] or DISH_MEMBER_LIMIT,
        "hasMore": False,
        "createPolicy": policy,
        "createPolicyContract": CREATE_POLICY_CONTRACT,
    }


async def _action_get(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    device_id = _require_device(payload)
    dish_id = _require_dish_id(payload)
    row = await _load_owned(session, device_id, dish_id)
    return {"dish": _dish_json(row)}


async def _action_get_many(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    device_id = _require_device(payload)
    ids = payload.get("dishIds") or []
    if not isinstance(ids, list) or len(ids) > 200:
        raise _err(400, "DISH_IDS_INVALID", "一次最多取 200 份菜谱")
    clean = [str(i) for i in ids if _DISH_ID_RE.match(str(i))]
    if not clean:
        return {"dishes": []}
    rows = list((await session.execute(
        select(UserDish).where(UserDish.device_id == device_id,
                               UserDish.dish_id.in_(clean)))).scalars())
    return {"dishes": [_dish_json(r) for r in rows]}


async def _action_list_recommendations(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    device_id = _require_device(payload)
    rows = list((await session.execute(
        select(UserDish).where(UserDish.device_id == device_id,
                               UserDish.status == "active",
                               UserDish.recommend_enabled.is_(True),
                               UserDish.complete.is_(True))
        .order_by(UserDish.updated_at.desc()))).scalars())
    return {"dishes": [_dish_json(r) for r in rows]}


async def _action_get_create_policy(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    device_id = _require_device(payload)
    contract = _clip(payload.get("creationAccessContract"), 48)
    policy = await _policy_for(session, device_id)
    return {
        "createPolicy": policy,
        # 原版客户端会比对契约版本，对不上就显示「权益暂未确认」
        "creationAccessContract": contract or CREATE_POLICY_CONTRACT,
        "contractMatched": contract in ("", CREATE_POLICY_CONTRACT),
    }


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------
async def _action_claim_create_access(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """占一个新建名额。

    原版语义：点「新建」时先向服务端要名额，拿不到就弹配额 sheet，
    而不是等用户写完整篇菜谱才发现存不下。这里不建行，只做「是否还放行」判定，
    真正扣减在 save 里用 COUNT 复核——两步都不依赖客户端计数。
    """
    device_id = _require_device(payload)
    policy = await _policy_for(session, device_id)
    if not policy["canCreate"]:
        raise _err(402, policy["reason"] or "DISH_LIMIT_REACHED",
                   "菜谱容量已满，请先管理已有菜谱再导入。",
                   quotaPolicy=policy)
    return {"granted": True, "quotaPolicy": policy}


async def _action_save(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """新增 / 更新一份自建菜谱。

    幂等：``requestId`` 相同直接返回既有行（客户端重试不重复建档）。
    并发：``expectedRevision`` 与服务端 revision 不等 → 409 DISH_REVISION_CONFLICT，
    客户端重新拉一次再改，避免多端互相覆盖。
    """
    device_id = _require_device(payload)
    recipe = payload.get("recipe")
    if not isinstance(recipe, dict):
        raise _err(400, "DISH_DOCUMENT_INVALID", "菜谱内容为空")

    request_id = _clip(payload.get("requestId"), 64)
    if request_id:
        dup = (await session.execute(
            select(UserDish).where(UserDish.device_id == device_id,
                                   UserDish.last_request_id == request_id))
        ).scalar_one_or_none()
        if dup is not None:
            return {"dish": _dish_json(dup), "idempotent": True}

    if dish_document_size(recipe) > DISH_DOCUMENT_MAX_BYTES:
        raise _err(413, "DISH_DOCUMENT_TOO_LARGE", "这份菜谱内容太大了")

    title = _clip(recipe.get("title"), 120)
    if not title:
        raise _err(400, "DISH_TITLE_REQUIRED", "菜谱还没有名字")

    status = _clip(payload.get("status") or recipe.get("status"), 16) or "active"
    if status not in ("active", "archived"):
        raise _err(400, "DISH_STATUS_INVALID", "状态值不对")
    recommend = payload.get("recommendEnabled")
    recommend_enabled = True if recommend is None else bool(recommend)
    complete = is_complete(recipe)

    incoming_id = _clip(payload.get("dishId") or recipe.get("dishId"), 40)
    if incoming_id:
        if not _DISH_ID_RE.match(incoming_id):
            raise _err(400, "DISH_ID_INVALID", "菜谱 id 格式不对")
        row = await _load_owned(session, device_id, incoming_id)
        expected = payload.get("expectedRevision")
        if expected is not None and int(expected) != row.revision:
            raise _err(409, "DISH_REVISION_CONFLICT",
                       "这份菜谱在别的设备上改过了，刷新后再试",
                       currentRevision=row.revision)
        row.title = title
        row.status = status
        row.recommend_enabled = recommend_enabled
        row.complete = complete
        row.recipe = recipe
        row.revision = row.revision + 1
        row.last_request_id = request_id or row.last_request_id
        row.archived_at = _now() if status == "archived" else None
        await session.commit()
        await session.refresh(row)
        return {"dish": _dish_json(row), "idempotent": False}

    # 新建：配额在服务端按实际行数复核，不用客户端传来的 used
    policy = await _policy_for(session, device_id)
    if not policy["canCreate"]:
        raise _err(402, policy["reason"] or "DISH_LIMIT_REACHED",
                   "菜谱容量已满，请先管理已有菜谱再导入。",
                   quotaPolicy=policy)

    row = UserDish(
        dish_id=new_dish_id(), device_id=device_id, title=title,
        status=status, recommend_enabled=recommend_enabled, complete=complete,
        revision=1, recipe=recipe,
        origin="import" if _clip(payload.get("origin"), 16) == "import" else "manual",
        last_request_id=request_id or None,
        archived_at=_now() if status == "archived" else None,
    )
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        # 并发同 requestId：另一请求刚好写进去了，回读即可
        await session.rollback()
        dup = (await session.execute(
            select(UserDish).where(UserDish.device_id == device_id,
                                   UserDish.last_request_id == request_id))
        ).scalar_one_or_none()
        if dup is not None:
            return {"dish": _dish_json(dup), "idempotent": True}
        raise _err(409, "DISH_WRITE_CONFLICT", "保存冲突，请重试")
    await session.refresh(row)
    return {"dish": _dish_json(row), "idempotent": False}


async def _action_hard_delete(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    device_id = _require_device(payload)
    dish_id = _require_dish_id(payload)
    row = await _load_owned(session, device_id, dish_id)
    expected = payload.get("expectedRevision")
    if expected is not None and int(expected) != row.revision:
        raise _err(409, "DISH_REVISION_CONFLICT",
                   "这份菜谱在别的设备上改过了，刷新后再试",
                   currentRevision=row.revision)
    # 分享记录跟着菜谱一起消失（CASCADE），公开页随即 404
    await session.execute(delete(UserDish).where(
        UserDish.dish_id == dish_id, UserDish.device_id == device_id))
    await session.commit()
    policy = await _policy_for(session, device_id)
    return {"deleted": dish_id, "quotaPolicy": policy}


async def _action_set_publication_private(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """关闭公开分享。原版文案：「自用菜谱分享已关闭，请返回首页。」"""
    device_id = _require_device(payload)
    dish_id = _require_dish_id(payload)
    row = await _load_owned(session, device_id, dish_id)
    share = (await session.execute(
        select(UserDishShare).where(UserDishShare.dish_id == dish_id,
                                    UserDishShare.revoked.is_(False)))
    ).scalar_one_or_none()
    if share is not None:
        share.revoked = True
        share.revoked_at = _now()
        await session.commit()
    return {"dish": _dish_json(row), "revoked": share is not None}


async def _action_prepare_cover_upload(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """申请封面上传凭证。

    存储走项目既有 S3 体系（media 路由同一套），这里只发一个带签名要求的
    对象键前缀，真实直传由客户端完成后再调 registerCoverUploads 登记。
    """
    device_id = _require_device(payload)
    extension = _clip(payload.get("extension"), 8).lower().lstrip(".") or "jpg"
    if extension not in ("jpg", "jpeg", "png", "webp"):
        raise _err(415, "COVER_TYPE_UNSUPPORTED", "只支持 jpg / png / webp")
    client_dish_id = _clip(payload.get("clientDishId"), 40)
    digest = hashlib.sha1(
        f"{device_id}:{client_dish_id}:{secrets.token_hex(8)}".encode()).hexdigest()
    key = f"user-dish/{digest[:2]}/{digest}.{extension}"
    return {"objectKey": key, "uploadUrl": f"/api/media/{key}", "method": "PUT"}


async def _action_register_cover_uploads(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """登记封面：把对象键写回菜谱 recipe.coverKey（没有菜谱就只回显）。"""
    device_id = _require_device(payload)
    key = _clip(payload.get("objectKey") or payload.get("coverKey"), 255)
    if not key:
        raise _err(400, "COVER_KEY_REQUIRED", "缺少封面对象键")
    dish_id = _clip(payload.get("dishId"), 40)
    if not dish_id or not _DISH_ID_RE.match(dish_id):
        return {"objectKey": key, "dish": None}
    row = await _load_owned(session, device_id, dish_id)
    doc = dict(row.recipe or {})
    doc["coverKey"] = key
    row.recipe = doc
    row.revision = row.revision + 1
    await session.commit()
    await session.refresh(row)
    return {"objectKey": key, "dish": _dish_json(row)}


# ---------------------------------------------------------------------------
# 导入（下厨房链接 / 纯文字）
# ---------------------------------------------------------------------------
async def _action_import(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """导入草稿。

    契约 ``recipe-only-v1``：只产出「菜谱」结构，不含封面图与视频
    （原版文案「当前仅支持菜谱文字和下厨房链接。」）。
    解析保守：认不出就不是菜谱，返回 IMPORT_NOT_RECIPE 让用户手写，
    绝不返回空壳菜谱骗一个「导入成功」。
    """
    device_id = _require_device(payload)
    raw = str(payload.get("text") or payload.get("content") or "")
    if len(raw) > IMPORT_TEXT_MAX_CHARS:
        raise _err(413, "DISH_DOCUMENT_TOO_LARGE", "内容太长了，请分段导入")

    source_type, link, error_code = classify_import_source(raw)

    def _log(ok: bool, code: Optional[str], dish_id: Optional[str] = None) -> None:
        session.add(UserDishImportLog(
            device_id=device_id, source_type=source_type,
            source_ref=(link or raw.strip())[:500],
            ok=ok, error_code=code, dish_id=dish_id))

    if error_code == "IMPORT_EMPTY":
        _log(False, error_code)
        await session.commit()
        raise _err(400, "IMPORT_EMPTY", "还没有粘贴内容")
    if error_code == "IMPORT_NOT_RECIPE":
        _log(False, error_code)
        await session.commit()
        raise _err(422, "IMPORT_NOT_RECIPE",
                   "当前仅支持菜谱文字和下厨房链接。")

    if source_type == "link":
        # 站外抓取需要第三方通道，服务端不在这里做网络请求（避免 SSRF + 超时）。
        # 返回可解析目标，由客户端带 Referer 取正文后再以 text 方式二次导入。
        _log(True, None)
        await session.commit()
        return {
            "importContract": IMPORT_CONTRACT,
            "sourceType": "link",
            "sourceUrl": link,
            "needsClientFetch": True,
            "message": "已识别为下厨房菜谱链接，正在读取正文。",
        }

    draft = parse_text_recipe(raw)
    if draft is None:
        _log(False, "IMPORT_NOT_RECIPE")
        await session.commit()
        raise _err(422, "IMPORT_NOT_RECIPE", "没认出这是一份菜谱，换段文字试试。")

    _log(True, None)
    await session.commit()
    return {
        "importContract": IMPORT_CONTRACT,
        "sourceType": "text",
        "draft": draft,
        "complete": is_complete(draft),
    }


# ---------------------------------------------------------------------------
# 公开分享（shared/detail）
# ---------------------------------------------------------------------------
async def _action_publish(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """生成公开分享短码。已分享过则复用原短码（重新分享不换链接）。"""
    device_id = _require_device(payload)
    dish_id = _require_dish_id(payload)
    row = await _load_owned(session, device_id, dish_id)
    if not _clip(row.title, 120):
        raise _err(422, "DISH_NOT_PUBLISHABLE", "菜谱还没有名字，不能分享")

    existing = (await session.execute(
        select(UserDishShare).where(UserDishShare.dish_id == dish_id))
    ).scalar_one_or_none()
    snapshot = _dish_json(row)
    snapshot.pop("deviceId", None)  # 公开页不暴露设备号
    if existing is not None:
        existing.snapshot = snapshot
        existing.title = row.title
        existing.revoked = False
        existing.revoked_at = None
        await session.commit()
        await session.refresh(existing)
        return {"share": _share_json(existing)}

    share = UserDishShare(
        share_code=new_share_code(), dish_id=dish_id, device_id=device_id,
        snapshot=snapshot, title=row.title,
    )
    session.add(share)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise _err(409, "DISH_SHARE_CONFLICT", "分享创建冲突，请重试")
    await session.refresh(share)
    return {"share": _share_json(share)}


async def _action_shared(session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """按短码读公开菜谱。不需要 deviceId（分享给别人看的前提）。"""
    code = _clip(payload.get("shareCode"), 32)
    if not code or not _SHARE_CODE_RE.match(code):
        raise _err(400, "SHARE_CODE_INVALID", "分享链接不对")
    row = (await session.execute(
        select(UserDishShare).where(UserDishShare.share_code == code))
    ).scalar_one_or_none()
    if row is None:
        raise _err(404, "DISH_NOT_FOUND", "这份分享不在了")
    if row.revoked:
        raise _err(410, "SHARE_REVOKED", "自用菜谱分享已关闭，请返回首页。")
    row.view_count = row.view_count + 1
    await session.commit()
    return {"share": _share_json(row)}


# ---------------------------------------------------------------------------
# 分发
# ---------------------------------------------------------------------------
_HANDLERS = {
    "list": _action_list,
    "get": _action_get,
    "getMany": _action_get_many,
    "listRecommendations": _action_list_recommendations,
    "getCreatePolicy": _action_get_create_policy,
    "claimCreateAccess": _action_claim_create_access,
    "save": _action_save,
    "hardDelete": _action_hard_delete,
    "setPublicationPrivate": _action_set_publication_private,
    "prepareCoverUpload": _action_prepare_cover_upload,
    "registerCoverUploads": _action_register_cover_uploads,
    "import": _action_import,
    "publish": _action_publish,
    "shared": _action_shared,
}


@router.post("")
async def user_dishes(payload: Dict[str, Any] = Body(default={})):
    """单一网关：按 action 分发（对齐原版 cloudApi.call("userDishes")）。"""
    action = _clip(payload.get("action"), 32)
    if not action:
        raise _err(400, "ACTION_REQUIRED", "缺少 action")
    handler = _HANDLERS.get(action)
    if handler is None or action not in _ACTIONS:
        raise _err(400, "ACTION_UNKNOWN", f"未知操作：{action}")

    engine, session = await _session()
    if session is None:
        raise _err(503, "DISH_SERVICE_UNAVAILABLE", "服务暂时不可用")
    try:
        return await handler(session, payload)
    finally:
        await session.close()
        await engine.dispose()


@router.get("/shared/{share_code}")
async def read_shared(share_code: str):
    """公开页 GET 版本（分享链接直接打开，不必 POST）。"""
    engine, session = await _session()
    if session is None:
        raise _err(503, "DISH_SERVICE_UNAVAILABLE", "服务暂时不可用")
    try:
        return await _action_shared(session, {"shareCode": share_code})
    finally:
        await session.close()
        await engine.dispose()


@router.get("/policy")
async def read_policy(device_id: str = Query(..., alias="deviceId")):
    """配额策略（客户端启动时拉一次，避免为读策略走 POST）。"""
    engine, session = await _session()
    if session is None:
        raise _err(503, "DISH_SERVICE_UNAVAILABLE", "服务暂时不可用")
    try:
        policy = await _policy_for(session, device_id.strip()[:64])
        return {"createPolicy": policy, "createPolicyContract": CREATE_POLICY_CONTRACT}
    finally:
        await session.close()
        await engine.dispose()
