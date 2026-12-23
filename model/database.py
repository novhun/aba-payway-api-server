import os
import urllib.parse
from uuid import uuid4
from dotenv import load_dotenv
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import declarative_base

load_dotenv()

raw_db_url = os.getenv("DATABASE_URL", "").strip()
if not raw_db_url:
    DATABASE_URL = "sqlite+aiosqlite:///aba_automation.db"
else:
    DATABASE_URL = raw_db_url

IS_SQLITE = "sqlite" in DATABASE_URL
IS_POSTGRES = "asyncpg" in DATABASE_URL or DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
IS_MYSQL = any(DATABASE_URL.startswith(p) for p in ("mysql://", "mysql+", "mariadb://", "mariadb+"))

# Auto-normalize postgres:// or postgresql:// to postgresql+asyncpg://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql+asyncpg://" + DATABASE_URL[len("postgres://"):]
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+asyncpg://" + DATABASE_URL[len("postgresql://"):]
# Auto-normalize mysql:// / mariadb:// / mysql+pymysql:// to mysql+aiomysql://
elif DATABASE_URL.startswith("mariadb+aiomysql://"):
    DATABASE_URL = "mysql+aiomysql://" + DATABASE_URL[len("mariadb+aiomysql://"):]
elif DATABASE_URL.startswith("mariadb://"):
    DATABASE_URL = "mysql+aiomysql://" + DATABASE_URL[len("mariadb://"):]
elif DATABASE_URL.startswith("mysql://"):
    DATABASE_URL = "mysql+aiomysql://" + DATABASE_URL[len("mysql://"):]
elif DATABASE_URL.startswith("mysql+pymysql://"):
    DATABASE_URL = "mysql+aiomysql://" + DATABASE_URL[len("mysql+pymysql://"):]
elif DATABASE_URL.startswith("mysql+asyncmy://"):
    DATABASE_URL = "mysql+aiomysql://" + DATABASE_URL[len("mysql+asyncmy://"):]

API_KEY = os.getenv("API_KEY", "your_super_secret_api_key_here")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin")

engine_kwargs = {
    "echo": False,
    "pool_pre_ping": True,
}

if IS_POSTGRES:
    # Clean incompatible query params (sslmode, pgbouncer, prepared_statement_cache_size)
    # that cause asyncpg.connect() TypeError on Supabase / Neon / Render URLs.
    parsed = urllib.parse.urlsplit(DATABASE_URL)
    q_params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    clean_q = []
    ssl_mode = None
    for k, v in q_params:
        kl = k.lower()
        if kl == "sslmode":
            ssl_mode = v.lower()
        elif kl in ("pgbouncer", "prepared_statement_cache_size", "statement_cache_size"):
            continue
        else:
            clean_q.append((k, v))
    DATABASE_URL = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(clean_q), parsed.fragment)
    )

    connect_args = {
        # Required for Supabase PgBouncer Transaction Pooler (port 6543)
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
    }
    if ssl_mode and ssl_mode != "disable":
        connect_args["ssl"] = ssl_mode
    elif "supabase.co" in DATABASE_URL or "supabase.com" in DATABASE_URL:
        connect_args["ssl"] = "require"

    engine_kwargs["pool_size"] = 10
    engine_kwargs["max_overflow"] = 20
    engine_kwargs["connect_args"] = connect_args
elif IS_SQLITE:
    engine_kwargs["connect_args"] = {
        "check_same_thread": False,
        "timeout": 15,
    }
else:
    # MySQL / MariaDB / Other databases
    engine_kwargs["pool_size"] = 10
    engine_kwargs["max_overflow"] = 20
    engine_kwargs["pool_recycle"] = 1800
    if IS_MYSQL:
        parsed = urllib.parse.urlsplit(DATABASE_URL)
        q_params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        clean_q = [(k, v) for k, v in q_params if k.lower() != "charset"]
        clean_q.append(("charset", "utf8mb4"))
        DATABASE_URL = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(clean_q), parsed.fragment)
        )

engine = create_async_engine(DATABASE_URL, **engine_kwargs)

if IS_SQLITE:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA cache_size=-64000;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
            cursor.execute("PRAGMA busy_timeout=5000;")
        except Exception:
            pass
        finally:
            cursor.close()

async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

Base = declarative_base()
