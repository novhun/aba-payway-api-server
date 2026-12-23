#!/usr/bin/env python3
"""
CLI helper for managing database-backed Admin users (admin_user table).
Usage:
    python3 manage_admin.py list
    python3 manage_admin.py create <username> [password] [--role ADMIN|SUPERADMIN]
    python3 manage_admin.py reset <username> [password]
    python3 manage_admin.py delete <username>
"""
import asyncio
import secrets
import string
import sys
from datetime import datetime

from sqlalchemy import func, select

from model.admin_user import AdminUser
from model.database import Base, async_session, engine
from service.admin_auth import hash_password


def _gen_password(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits + "@#_-"
    return "".join(secrets.choice(alphabet) for _ in range(length))


async def _ensure_table():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def cmd_list():
    await _ensure_table()
    async with async_session() as db:
        rows = (await db.execute(select(AdminUser).order_by(AdminUser.id))).scalars().all()
    if not rows:
        print("No admin users found in database.")
        return 0
    print(f"{'ID':<4} {'USERNAME':<20} {'ROLE':<12} {'STATUS':<10} {'UPDATED_AT'}")
    print("-" * 70)
    for r in rows:
        dt = r.updated_at.strftime("%Y-%m-%d %H:%M:%S") if r.updated_at else "-"
        print(f"{r.id:<4} {r.username:<20} {r.role:<12} {r.status:<10} {dt}")
    return 0


async def cmd_create(username: str, password: str = "", role: str = "ADMIN"):
    uname = username.strip()
    if not uname or len(uname) < 2:
        print("ERROR: Username must be at least 2 characters.", file=sys.stderr)
        return 1
    pw = password if password else _gen_password(20)
    if len(pw) < 4:
        print("ERROR: Password must be at least 4 characters.", file=sys.stderr)
        return 1

    await _ensure_table()
    async with async_session() as db:
        existing = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if existing:
            print(f"ERROR: Admin user '{uname}' already exists. Use 'reset' to change password.", file=sys.stderr)
            return 1
        db.add(
            AdminUser(
                username=uname,
                password_hash=hash_password(pw),
                role=role.upper(),
                status="ACTIVE",
            )
        )
        await db.commit()

    print(f"CREATED_USER={uname}")
    print(f"CREATED_PASS={pw}")
    print(f"OK: Created database admin user '{uname}' (role={role.upper()}).")
    return 0


async def cmd_reset(username: str, password: str = ""):
    uname = username.strip()
    if not uname:
        print("ERROR: Username is required.", file=sys.stderr)
        return 1
    pw = password if password else _gen_password(20)
    if len(pw) < 4:
        print("ERROR: Password must be at least 4 characters.", file=sys.stderr)
        return 1

    await _ensure_table()
    async with async_session() as db:
        user = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if user:
            user.password_hash = hash_password(pw)
            user.status = "ACTIVE"
            user.updated_at = datetime.utcnow()
            action = "reset"
        else:
            db.add(
                AdminUser(
                    username=uname,
                    password_hash=hash_password(pw),
                    role="SUPERADMIN",
                    status="ACTIVE",
                )
            )
            action = "created"
        await db.commit()

    print(f"RESET_USER={uname}")
    print(f"RESET_PASS={pw}")
    print(f"OK: Password {action} in database for admin user '{uname}'.")
    return 0


async def cmd_delete(username: str):
    uname = username.strip()
    await _ensure_table()
    async with async_session() as db:
        user = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not user:
            print(f"ERROR: Admin user '{uname}' not found.", file=sys.stderr)
            return 1
        active_count = (
            await db.execute(select(func.count(AdminUser.id)).where(AdminUser.status == "ACTIVE"))
        ).scalar() or 0
        if user.status == "ACTIVE" and active_count <= 1:
            print("ERROR: Cannot delete the last active admin user.", file=sys.stderr)
            return 1
        await db.delete(user)
        await db.commit()
    print(f"OK: Deleted admin user '{uname}'.")
    return 0


async def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0

    cmd = args[0].lower()
    if cmd == "list":
        return await cmd_list()
    elif cmd == "create":
        if len(args) < 2:
            print("Usage: python3 manage_admin.py create <username> [password] [--role ADMIN|SUPERADMIN]", file=sys.stderr)
            return 1
        role = "ADMIN"
        pos = []
        i = 1
        while i < len(args):
            if args[i] == "--role" and i + 1 < len(args):
                role = args[i + 1]
                i += 2
            else:
                pos.append(args[i])
                i += 1
        uname = pos[0]
        pw = pos[1] if len(pos) > 1 else ""
        return await cmd_create(uname, pw, role)
    elif cmd == "reset":
        if len(args) < 2:
            print("Usage: python3 manage_admin.py reset <username> [password]", file=sys.stderr)
            return 1
        uname = args[1]
        pw = args[2] if len(args) > 2 else ""
        return await cmd_reset(uname, pw)
    elif cmd == "delete":
        if len(args) < 2:
            print("Usage: python3 manage_admin.py delete <username>", file=sys.stderr)
            return 1
        return await cmd_delete(args[1])
    else:
        print(f"ERROR: Unknown command '{cmd}'.", file=sys.stderr)
        print(__doc__.strip())
        return 1


if __name__ == "__main__":
    rc = asyncio.run(main())
    sys.exit(rc)
