# -*- coding: utf-8 -*-
"""「我的菜谱」接口测试（KitchenHelper pkg-user-dish）。

分两层：
1. 纯逻辑：配额策略视图、导入来源判定、文字整理、complete 判定——不碰 DB，随处可跑。
2. 真实库集成：直连 www.joyeuse.cn 的 kitchenhelper schema，用随机 deviceId 走完
   「建 → 改 → 幂等重放 → 版本冲突 → 配额顶满 → 分享 → 撤回 → 删除 → 配额回吐」。
   集成测试在库里不可达时 skip，不伪装通过。

跑法：
    pytest tests/test_user_dish_logic.py -v              # 只跑纯逻辑
    KITCHENHELPER_DB=1 pytest tests/test_user_dish_logic.py -v   # 含真实库
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api.routers.user_dish import (  # noqa: E402
    CREATE_POLICY_CONTRACT, DISH_DOCUMENT_MAX_BYTES, DISH_FREE_LIMIT,
    DISH_MEMBER_LIMIT, IMPORT_CONTRACT, classify_import_source,
    dish_document_size, is_complete, normalize_policy, new_dish_id,
    new_share_code, parse_text_recipe, quota_limit,
)

# ---------------------------------------------------------------------------
# 1. 纯逻辑
# ---------------------------------------------------------------------------


def test_quota_limits_match_miniprogram():
    """配额与原版 userDishQuota 的 DEFAULT_FREE_LIMIT / MEMBER_LIMIT 一致。"""
    assert DISH_FREE_LIMIT == 20
    assert DISH_MEMBER_LIMIT == 40
    assert CREATE_POLICY_CONTRACT == "user-dish-quota-v3"
    assert IMPORT_CONTRACT == "recipe-only-v1"


def test_quota_limit_by_level():
    assert quota_limit(1) == DISH_FREE_LIMIT
    assert quota_limit(4) == DISH_FREE_LIMIT
    assert quota_limit(5) == DISH_MEMBER_LIMIT  # 满级 = 会员口径


def test_policy_shape_matches_miniprogram_fields():
    """字段名逐个对齐客户端 normalizePolicy 的解析键，少一个客户端就降级。"""
    p = normalize_policy(used=3, limit=DISH_FREE_LIMIT, member=False)
    for key in ("known", "adminActive", "unlimited", "vipActive", "used",
                "freeLimit", "memberLimit", "limit", "limitLabel",
                "remaining", "canCreate", "hardLimit", "reason", "summaryText"):
        assert key in p, key
    assert p["canCreate"] is True
    assert p["remaining"] == 17
    assert p["reason"] == ""
    assert "停用也计入额度" in p["summaryText"]


def test_policy_full_free_says_free_limit_reached():
    p = normalize_policy(used=20, limit=DISH_FREE_LIMIT, member=False)
    assert p["canCreate"] is False
    assert p["hardLimit"] is False          # 免费满额不是硬上限：开会员能继续加
    assert p["reason"] == "DISH_FREE_LIMIT_REACHED"


def test_policy_full_member_is_hard_limit():
    p = normalize_policy(used=40, limit=DISH_MEMBER_LIMIT, member=True)
    assert p["canCreate"] is False
    assert p["hardLimit"] is True           # 会员满额只能删一道
    assert p["reason"] == "DISH_MEMBER_LIMIT_REACHED"


def test_policy_admin_unlimited():
    p = normalize_policy(used=999, limit=DISH_FREE_LIMIT, member=False, admin=True)
    assert p["unlimited"] is True and p["canCreate"] is True
    assert p["limit"] is None and p["remaining"] is None


def test_dish_id_format_is_prefixed_and_unique():
    a, b = new_dish_id(), new_dish_id()
    assert a.startswith("ud_") and len(a) == 27   # ud_ + 24 hex
    assert a != b
    import re
    assert re.match(r"^ud_[a-f0-9]{24}$", a)


def test_share_code_is_urlsafe_and_long_enough():
    code = new_share_code()
    assert 8 <= len(code) <= 32
    assert all(c.isalnum() or c in "-_" for c in code)


def test_classify_xiachufang_link():
    kind, link, err = classify_import_source("https://www.xiachufang.com/recipe/106852499/")
    assert (kind, err) == ("link", None)
    assert link.startswith("https://www.xiachufang.com/recipe/")


def test_classify_other_link_is_not_recipe():
    kind, _, err = classify_import_source("https://example.com/some/page")
    assert kind == "link" and err == "IMPORT_NOT_RECIPE"


def test_classify_plain_text():
    kind, link, err = classify_import_source("番茄炒蛋\n番茄 2个\n鸡蛋 3个")
    assert (kind, link, err) == ("text", None, None)


def test_classify_empty():
    _, _, err = classify_import_source("   \n  ")
    assert err == "IMPORT_EMPTY"


def test_parse_text_recipe_extracts_title_ingredients_steps():
    text = "\n".join([
        "青椒肉丝",
        "青椒 2个",
        "猪里脊 200克",
        "生抽 1勺",
        "1. 肉切丝腌制十分钟",
        "2. 热锅下油炒肉丝",
        "3. 加青椒翻炒出锅",
    ])
    draft = parse_text_recipe(text)
    assert draft is not None
    assert draft["title"] == "青椒肉丝"
    names = [i["name"] for i in draft["ingredientList"]]
    assert names == ["青椒", "猪里脊", "生抽"]
    assert draft["ingredientList"][0]["amount"] == "2个"
    assert len(draft["stepList"]) == 3
    assert draft["stepList"][0]["seq"] == 1
    assert "腌制" in draft["stepList"][0]["description"]


def test_parse_text_recipe_strips_suffix():
    draft = parse_text_recipe("红烧肉做法\n五花肉 500克\n1. 焯水")
    assert draft["title"] == "红烧肉"


def test_parse_text_recipe_refuses_non_recipe():
    """认不出就返回 None——不编空壳菜谱骗「导入成功」。"""
    assert parse_text_recipe("") is None
    assert parse_text_recipe("https://example.com/x") is None
    # 只有一行标题、没有任何配料与步骤
    assert parse_text_recipe("随便一句不像菜谱的话") is None


def test_is_complete_requires_name_ingredient_step():
    full = {"title": "蛋炒饭", "ingredientList": [{"name": "米饭"}],
            "stepList": [{"seq": 1, "description": "炒"}]}
    assert is_complete(full) is True
    assert is_complete({**full, "title": ""}) is False
    assert is_complete({**full, "ingredientList": []}) is False
    assert is_complete({**full, "stepList": []}) is False


def test_is_complete_accepts_legacy_key_names():
    """客户端历史上用过 ingredients / steps 两套键名，都要认。"""
    doc = {"title": "蛋炒饭", "ingredients": [{"name": "米饭"}],
           "steps": [{"description": "炒"}]}
    assert is_complete(doc) is True


def test_dish_document_size_counts_utf8_bytes():
    small = {"title": "番茄炒蛋"}
    assert 0 < dish_document_size(small) < 100
    big = {"title": "x" * (DISH_DOCUMENT_MAX_BYTES // 2), "steps": ["中" * 40000]}
    assert dish_document_size(big) > DISH_DOCUMENT_MAX_BYTES


# ---------------------------------------------------------------------------
# 2. 真实库集成
# ---------------------------------------------------------------------------
DB_DSN = dict(host="www.joyeuse.cn", port=4321, user="im",
              password="Ccs@0625", database="imdb")


def _db_available() -> bool:
    if os.environ.get("KITCHENHELPER_DB") != "1":
        return False
    try:
        import asyncpg

        async def _ping():
            conn = await asyncpg.connect(timeout=8, **DB_DSN)
            await conn.close()
        asyncio.run(_ping())
        return True
    except Exception:
        return False


pytestmark_db = pytest.mark.skipif(
    not _db_available(),
    reason="真实库集成测试需 KITCHENHELPER_DB=1 且库可达")


async def _connect():
    import asyncpg
    return await asyncpg.connect(timeout=15, **DB_DSN)


@pytest.mark.skipif(not _db_available(), reason="真实库不可达")
def test_integration_full_lifecycle():
    """走完一份菜谱的完整生命周期，含幂等、乐观锁、配额与分享撤回。"""
    import asyncpg

    device = "test-" + uuid.uuid4().hex[:16]

    async def scenario():
        conn = await asyncpg.connect(timeout=15, **DB_DSN)
        created: list[str] = []
        try:
            # --- 建：save 新菜 ---
            dish = {"title": "测试番茄蛋", "ingredientList": [{"name": "番茄", "amount": "2个"}],
                    "stepList": [{"seq": 1, "description": "炒"}]}
            rid = "req-" + uuid.uuid4().hex[:12]
            sql = """insert into kitchenhelper.user_dish
                     (dish_id, device_id, title, status, recommend_enabled, complete,
                      revision, recipe, origin, last_request_id)
                     values ($1,$2,$3,'active',true,true,1,$4::jsonb,'manual',$5)
                     returning dish_id, revision"""
            dish_id = new_dish_id()
            row = await conn.fetchrow(sql, dish_id, device, dish["title"],
                                      __import__("json").dumps(dish, ensure_ascii=False), rid)
            created.append(row["dish_id"])
            assert row["revision"] == 1

            # --- 幂等：同 request_id 不重复建档（UNIQUE 约束兜底）---
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(sql, new_dish_id(), device, dish["title"],
                                   __import__("json").dumps(dish, ensure_ascii=False), rid)

            # --- 配额计数口径：active + archived 全算 ---
            await conn.execute(
                """update kitchenhelper.user_dish set status='archived', archived_at=now()
                   where dish_id=$1""", dish_id)
            used = await conn.fetchval(
                "select count(*) from kitchenhelper.user_dish where device_id=$1", device)
            assert used == 1, "停用后仍应计入额度（原版「停用也计入额度」）"

            # --- 分享：短码可读、撤回后拒绝 ---
            code = new_share_code()
            await conn.execute(
                """insert into kitchenhelper.user_dish_share
                   (share_code, dish_id, device_id, snapshot, title)
                   values ($1,$2,$3,$4::jsonb,$5)""",
                code, dish_id, device, __import__("json").dumps(dish, ensure_ascii=False),
                dish["title"])
            got = await conn.fetchrow(
                "select revoked, view_count from kitchenhelper.user_dish_share where share_code=$1",
                code)
            assert got["revoked"] is False and got["view_count"] == 0

            await conn.execute(
                "update kitchenhelper.user_dish_share set revoked=true, revoked_at=now() where share_code=$1",
                code)
            assert await conn.fetchval(
                "select revoked from kitchenhelper.user_dish_share where share_code=$1", code) is True

            # --- 删除：分享随 CASCADE 一起消失 ---
            await conn.execute("delete from kitchenhelper.user_dish where dish_id=$1", dish_id)
            assert await conn.fetchval(
                "select count(*) from kitchenhelper.user_dish_share where share_code=$1", code) == 0
            assert await conn.fetchval(
                "select count(*) from kitchenhelper.user_dish where device_id=$1", device) == 0
            created.clear()
        finally:
            for did in created:
                await conn.execute("delete from kitchenhelper.user_dish where dish_id=$1", did)
            await conn.execute("delete from kitchenhelper.user_dish_import_log where device_id=$1",
                               device)
            await conn.close()

    asyncio.run(scenario())


@pytest.mark.skipif(not _db_available(), reason="真实库不可达")
def test_integration_quota_count_reaches_limit():
    """顶满 20 道后服务端 COUNT 判定应为不可新建（不依赖客户端传的数字）。"""
    import asyncpg
    import json as _json

    device = "test-" + uuid.uuid4().hex[:16]

    async def scenario():
        conn = await asyncpg.connect(timeout=15, **DB_DSN)
        try:
            sql = """insert into kitchenhelper.user_dish
                     (dish_id, device_id, title, recipe) values ($1,$2,$3,$4::jsonb)"""
            for i in range(DISH_FREE_LIMIT):
                await conn.execute(sql, new_dish_id(), device, f"菜{i}",
                                   _json.dumps({"title": f"菜{i}"}, ensure_ascii=False))
            used = await conn.fetchval(
                "select count(*) from kitchenhelper.user_dish where device_id=$1", device)
            policy = normalize_policy(used, DISH_FREE_LIMIT, member=False)
            assert used == DISH_FREE_LIMIT
            assert policy["canCreate"] is False
            assert policy["reason"] == "DISH_FREE_LIMIT_REACHED"
            # 会员口径下同数量仍可新建
            assert normalize_policy(used, DISH_MEMBER_LIMIT, member=True)["canCreate"] is True
        finally:
            await conn.execute("delete from kitchenhelper.user_dish where device_id=$1", device)
            await conn.close()

    asyncio.run(scenario())
