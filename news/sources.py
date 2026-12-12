"""News source catalogue. Feed URLs can change over time: run `python bot.py --check-sources` to confirm each one."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from config import Config


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    publisher: str
    min_interval: int
    category: str | None = None
    explicit_ticker: str | None = None
    user_agent: str | None = None
    delay: float = 0.0  # politeness pause after hitting this source
    provider: str = "rss"  # rss | sec


CNBC = {"top-news": 100003114, "business": 10001147, "finance": 10000664, "investing": 15839069,
        "technology": 19854910, "earnings": 15839135}


def general_sources(cfg: Config) -> list[Source]:
    out = [Source(f"cnbc:{k}", f"https://www.cnbc.com/id/{i}/device/rss/rss.html", "CNBC", cfg.news_interval)
           for k, i in CNBC.items()]
    out.append(Source("prnewswire:all", "https://www.prnewswire.com/rss/news-releases-list.rss",
                      "PR Newswire", cfg.news_interval))
    out += [Source(f"extra:{n}", u, n, cfg.news_interval) for n, u in cfg.extra_feeds]
    return out


def build_sources(cfg: Config, tickers: list[str]) -> list[Source]:
    out = general_sources(cfg)
    for t in tickers:
        if cfg.enable_sec:  # URL is resolved by the SEC adapter (ticker -> CIK) at poll time
            out.append(Source(f"sec:{t}", "https://data.sec.gov/submissions/", "SEC EDGAR", max(cfg.news_interval, 900),
                              category="SEC Filing", explicit_ticker=t, user_agent=cfg.sec_user_agent,
                              delay=0.25, provider="sec"))
        if cfg.enable_yahoo:
            out.append(Source(
                f"yahoo:{t}", f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={quote(t)}&region=US&lang=en-US",
                "Yahoo Finance", max(cfg.news_interval, 600), delay=0.25))
    return out
