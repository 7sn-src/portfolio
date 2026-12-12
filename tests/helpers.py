import tempfile
from datetime import datetime, timezone

from database import Database
from models import StockEntry

NOW = datetime(2026, 10, 23, 7, 30, tzinfo=timezone.utc)
STOCKS = [
    {"ticker": "MSFT", "company_name": "Microsoft Corporation"},
    {"ticker": "AAPL", "company_name": "Apple Inc."},
    {"ticker": "ALL", "company_name": "Allstate Corp"},
    {"ticker": "TGT", "company_name": "Target Corporation"},
    {"ticker": "GOOGL", "company_name": "Alphabet Inc. Class A"},
    {"ticker": "KO", "company_name": "Coca-Cola Company"},
]


def tmpdb():
    d = tempfile.mkdtemp()
    return Database(f"{d}/t.db"), f"{d}/t.db"


def E(t, n=None, q=None, a=None):
    return StockEntry(t, n, q, a)


def rss(items):
    body = "".join(f"<item><title><![CDATA[{t}]]></title><link>{u}</link><description><![CDATA[{d}]]></description>"
                   f"<pubDate>Fri, 23 Oct 2026 06:00:00 GMT</pubDate></item>" for t, u, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode()
