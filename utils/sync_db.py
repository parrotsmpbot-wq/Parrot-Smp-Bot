"""A synchronous PyMongo database for code that was written around `asyncio.to_thread(db[...]...)`
(the Build Service). The rest of the bot uses Motor; this is a separate small connection."""
from pymongo import MongoClient

from config import settings

_client = None


def get_sync_db():
    global _client
    if _client is None:
        _client = MongoClient(settings.MONGO_URI, serverSelectionTimeoutMS=8000)
    return _client[settings.MONGO_DB_NAME]
