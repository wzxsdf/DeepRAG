# ponytail: MySQL执行层 — 连接池 + 通用execute/fetch/fetchrow/事务; 领域SQL下沉到Repository(阶段4)
# FIX-02(20261223): 增加dedicated_conn — 会话级操作(MySQL命名锁GET_LOCK/RELEASE_LOCK、
# FOR UPDATE SKIP LOCKED认领事务)必须在同一条连接上完成; 池模式每次execute可能换连接, 锁会散落到多个会话。

from contextlib import asynccontextmanager
from typing import Optional

import aiomysql

from src.core.config import MySQLCfg


class MySQLStore:
    def __init__(
        self,
        cfg: MySQLCfg | None = None,
        host: str = "localhost",
        port: int = 3306,
        db: str = "deeprag",  # ponytail: 支持 MYSQL_DATABASE 和 MYSQL_DB
        user: str = "deeprag",
        password: str = "deeprag_dev",
    ):
        if cfg is not None:  # ponytail: cfg注入(阶段1), 旧kwargs调用向后兼容
            host, port, db, user, password = cfg.host, cfg.port, cfg.db, cfg.user, cfg.password
        self.host = host
        self.port = port
        self.db = db
        self.user = user
        self.password = password
        self.pool: Optional[aiomysql.Pool] = None

    async def connect(self):
        """创建连接池"""
        self.pool = await aiomysql.create_pool(
            host=self.host,
            port=self.port,
            db=self.db,
            user=self.user,
            password=self.password,
            autocommit=True,
        )

    async def close(self):
        """关闭连接池"""
        if self.pool:
            self.pool.close()
            await self.pool.wait_closed()

    async def execute(self, query: str, *args):
        """执行SQL(写/DDL), 返回rowcount. autocommit, 每次execute独立连接."""
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(query, args)
                return cursor.rowcount

    async def fetch(self, query: str, *args):
        """查询多行(dict)"""
        async with self.pool.acquire() as conn:
            async with conn.cursor(aiomysql.DictCursor) as cursor:
                await cursor.execute(query, args)
                return await cursor.fetchall()

    async def fetchrow(self, query: str, *args):
        """查询单行(dict|None)"""
        async with self.pool.acquire() as conn:
            async with conn.cursor(aiomysql.DictCursor) as cursor:
                await cursor.execute(query, args)
                return await cursor.fetchone()

    async def execute_transaction(self, queries: list[tuple[str, tuple]]) -> list[int]:
        """单连接内执行多条SQL并事务提交(级联删除用, 替代autocommit). 任一失败rollback.
        返回各语句rowcount(WP-03原子发布用: 检查active版本切换是否真的命中).
        ponytail: pool.acquire共享一个conn, begin/commit/rollback包事务; Qdrant/OSS在调用方事务外删(幂等).
        注意(20261223验收): rowcount是"实际变化行数"而非"匹配行数"(未开FOUND_ROWS) —
        无变化的UPDATE也返回0, 不能用它推断"行不存在/条件不满足", fencing判定要用显式SELECT."""
        async with self.pool.acquire() as conn:
            await conn.begin()
            try:
                rowcounts: list[int] = []
                async with conn.cursor() as cursor:
                    for query, args in queries:
                        await cursor.execute(query, args)
                        rowcounts.append(cursor.rowcount)
                await conn.commit()
                return rowcounts
            except Exception:
                await conn.rollback()
                raise

    @asynccontextmanager
    async def dedicated_conn(self):
        """从池取一条专用连接供整个with块使用(结束归还池). 返回DedicatedConn:
        与本类同签名的execute/fetch/fetchrow + begin/commit/rollback — 迁移与claim事务用."""
        async with self.pool.acquire() as conn:
            yield DedicatedConn(conn)


class DedicatedConn:
    """绑定单条池连接的执行器: 与MySQLStore.execute/fetch/fetchrow同签名(迁移apply函数两者皆可收).
    另暴露begin/commit/rollback供过程化事务(SKIP LOCKED认领等). 连接生命周期由dedicated_conn管理."""

    def __init__(self, conn):
        self._conn = conn

    async def execute(self, query: str, *args):
        async with self._conn.cursor() as cursor:
            await cursor.execute(query, args)
            return cursor.rowcount

    async def fetch(self, query: str, *args):
        async with self._conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(query, args)
            return await cursor.fetchall()

    async def fetchrow(self, query: str, *args):
        async with self._conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(query, args)
            return await cursor.fetchone()

    async def begin(self):
        await self._conn.begin()

    async def commit(self):
        await self._conn.commit()

    async def rollback(self):
        await self._conn.rollback()
