"""keys调整批量接口的访问网页网址（wz_url）三态测试。

内存 SQLite + 真实调用 batch_update_key_models，验证：
- set 模式：批量写入 wz_url
- clear 模式：显式传 null 清空
- keep 模式：payload 不带 wz_url 字段时保持原值
"""

import asyncio
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))


async def _make_session():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import models  # noqa: F401 注册全部模型
    from models.base import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    return engine, maker


async def _seed_keys(maker):
    from models import ApiKey

    async with maker() as session:
        session.add_all([
            ApiKey(name="k1", provider="openai", api_key="sk-1", base_url="https://a.example.com", wz_url="https://old.example.com"),
            ApiKey(name="k2", provider="openai", api_key="sk-2", base_url="https://a.example.com", wz_url=None),
        ])
        await session.commit()


def _run(main_coro_factory):
    async def runner():
        engine, maker = await _make_session()
        try:
            await _seed_keys(maker)
            async with maker() as session:
                await main_coro_factory(session, maker)
        finally:
            await engine.dispose()
    asyncio.run(runner())


async def _fetch_keys(session):
    from sqlalchemy import select
    from models import ApiKey

    rows = (await session.execute(select(ApiKey).order_by(ApiKey.id))).scalars().all()
    return [(row.name, row.wz_url) for row in rows]


def _run(main_coro_factory):
    async def runner():
        engine, maker = await _make_session()
        try:
            await _seed_keys(maker)
            async with maker() as session:
                await main_coro_factory(session)
        finally:
            await engine.dispose()
    asyncio.run(runner())


def test_batch_set_wz_url():
    from routers.admin import ApiKeyBatchUpdateModelsRequest, batch_update_key_models

    async def main(session):
        result = await batch_update_key_models(
            ApiKeyBatchUpdateModelsRequest(scope="selected", key_ids=[1, 2], wz_url="https://web.example.com"),
            session,
        )
        assert result.count == 2
        assert await _fetch_keys(session) == [("k1", "https://web.example.com"), ("k2", "https://web.example.com")]

    _run(main)


def test_batch_clear_wz_url():
    from routers.admin import ApiKeyBatchUpdateModelsRequest, batch_update_key_models

    async def main(session):
        result = await batch_update_key_models(
            ApiKeyBatchUpdateModelsRequest(scope="selected", key_ids=[1, 2], wz_url=None),
            session,
        )
        assert result.count == 2
        assert await _fetch_keys(session) == [("k1", None), ("k2", None)]

    _run(main)


def test_batch_keep_wz_url_untouched():
    from routers.admin import ApiKeyBatchUpdateModelsRequest, batch_update_key_models

    async def main(session):
        # payload 不携带 wz_url 字段；只改权重（wz_url 保持原值）
        result = await batch_update_key_models(
            ApiKeyBatchUpdateModelsRequest(scope="selected", key_ids=[1, 2], weight=3),
            session,
        )
        assert result.count == 2
        assert await _fetch_keys(session) == [("k1", "https://old.example.com"), ("k2", None)]

    _run(main)


def test_batch_rejects_when_nothing_selected():
    import pytest
    from fastapi import HTTPException

    from routers.admin import ApiKeyBatchUpdateModelsRequest, batch_update_key_models

    async def main(session):
        with pytest.raises(HTTPException) as exc_info:
            await batch_update_key_models(
                ApiKeyBatchUpdateModelsRequest(scope="selected", key_ids=[1, 2]),
                session,
            )
        assert exc_info.value.status_code == 400

    _run(main)

