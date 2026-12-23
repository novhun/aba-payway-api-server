import os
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
IS_POSTGRES = "asyncpg" in DATABASE_URL

API_KEY = os.getenv("API_KEY", "your_super_secret_api_key_here")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin")

engine_kwargs = {
    "echo": False,
    "pool_pre_ping": True,
}

if IS_POSTGRES:
    if "?" not in DATABASE_URL:
        DATABASE_URL += "?prepared_statement_cache_size=0"
    elif "prepared_statement_cache_size=0" not in DATABASE_URL:
        DATABASE_URL += "&prepared_statement_cache_size=0"
    engine_kwargs["pool_size"] = 10
    engine_kwargs["max_overflow"] = 20
    engine_kwargs["connect_args"] = {
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
    }
elif IS_SQLITE:
    engine_kwargs["connect_args"] = {
        "check_same_thread": False,
        "timeout": 15,
    }
else:
    # MySQL / Other databases
    engine_kwargs["pool_size"] = 10
    engine_kwargs["max_overflow"] = 20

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
