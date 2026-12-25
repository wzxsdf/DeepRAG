"""`deeprag admin bootstrap`: 从服务器本机创建首个管理员（v1.1）。"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import uuid


def add_parser(sub) -> None:
    adm = sub.add_parser("admin", help="管理员运维：创建首个管理员")
    asub = adm.add_subparsers(dest="admin_command", metavar="<subcommand>", required=True)
    b = asub.add_parser("bootstrap", help="创建/提升管理员；不传 --password 时生成一次性临时密码")
    b.add_argument("--email", required=True)
    b.add_argument("--name", default="")
    b.add_argument("--password", default=None, help="可选；省略则随机生成并只打印一次")
    b.set_defaults(func=run_cmd)


def _run(args) -> int:
    async def go() -> int:
        from src.core.config import get_settings
        from src.security.accounts import normalize_email, valid_email, validate_password
        from src.security.auth import hash_password
        from src.storage.mysql import MySQLStore
        from src.storage.repositories import UserRepository
        from src.storage.repositories_v11 import AccountAdminRepository, AuditLogRepository

        email = normalize_email(args.email)
        if not valid_email(email):
            print("✗ 邮箱格式不合法")
            return 1
        password = args.password or secrets.token_urlsafe(12)
        problem = validate_password(password, get_settings().auth_min_password_length)
        if problem:
            print(f"✗ {problem}")
            return 1
        s = get_settings()
        mysql = MySQLStore(cfg=s.mysql_cfg)
        await mysql.connect()
        try:
            users = UserRepository(mysql)
            admins = AccountAdminRepository(mysql)
            existing = await users.find_by_email(email)
            if existing is None:
                user_id = str(uuid.uuid4())
                await users.create(user_id, "default", email, args.name.strip()[:100],
                                   hash_password(password), role="admin")
                action = "admin.bootstrap.create"
            else:
                user_id = existing.id
                if existing.role != "admin":
                    await admins.set_role(user_id, "admin")
                if not existing.is_active:
                    await admins.set_active(user_id, True)
                if args.password:
                    await admins.set_password_hash(user_id, hash_password(password))
                action = "admin.bootstrap.promote"
            await AuditLogRepository(mysql).record(
                "cli", action, target_type="user", target_id=user_id, details={"email": email})
            print(f"✓ 管理员已就绪: {email} ({user_id})")
            if existing is None or args.password:
                print("临时密码（只显示一次，请安全保存后尽快修改）: " + password)
            else:
                print("已保留现有密码；未传 --password 不会重置密码。")
            return 0
        finally:
            await mysql.close()

    try:
        return asyncio.run(go())
    except Exception as e:
        print(f"✗ admin bootstrap 失败: {type(e).__name__}: {e}")
        return 1


def run_cmd(args: argparse.Namespace) -> int:
    return _run(args)
