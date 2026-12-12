"""Regions, their exchanges and the US-listed proxy ETFs used as data (Finnhub free plan = US-listed securities only).

EVERY NUMBER IN A DIGEST IS A PROXY: the 1-day change of a US-listed ETF versus the previous US close, never a local index.
Sector data: US-listed regional sector ETFs barely exist; only Europe Financials (EUFN, confirmed listed 2026-12-10 on the
issuer page) is used. Every other region shows no sector table. Unverified candidates (KWEB, CQQQ, CHIQ ...) are NOT used.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Proxy:
    symbol: str
    label: str  # what it stands for, e.g. "Japan"
    name: str  # exact fund name, shown in the digest legend


@dataclass(frozen=True)
class Region:
    key: str
    label: str
    exchanges: tuple[str, ...]
    headline: Proxy  # the region's headline proxy
    members: tuple[Proxy, ...] = ()
    sectors: tuple[Proxy, ...] = ()
    us_lag: bool = False  # closes BEFORE the US session: a US-listed proxy only reflects the close once it has traded afterwards
    feed: str = "world"  # CNBC feed id key (see digest.headlines)
    keywords: tuple[str, ...] = ()  # headline filter; empty = no filter (the feed is already regional)


EWJ = Proxy("EWJ", "Japan", "iShares MSCI Japan ETF")
EWH = Proxy("EWH", "Hong Kong", "iShares MSCI Hong Kong ETF")
FXI = Proxy("FXI", "China (large caps)", "iShares China Large-Cap ETF")
EWY = Proxy("EWY", "South Korea", "iShares MSCI South Korea ETF")
INDA = Proxy("INDA", "India", "iShares MSCI India ETF")
AAXJ = Proxy("AAXJ", "Asia ex Japan", "iShares MSCI All Country Asia ex Japan ETF")
EWA = Proxy("EWA", "Australia", "iShares MSCI Australia ETF")
VGK = Proxy("VGK", "Europe", "Vanguard FTSE Europe ETF")
EWU = Proxy("EWU", "United Kingdom", "iShares MSCI United Kingdom ETF")
EWG = Proxy("EWG", "Germany", "iShares MSCI Germany ETF")
EWQ = Proxy("EWQ", "France", "iShares MSCI France ETF")
EUFN = Proxy("EUFN", "Europe Financials", "iShares MSCI Europe Financials ETF")
EZA = Proxy("EZA", "South Africa", "iShares MSCI South Africa ETF")
EWZ = Proxy("EWZ", "Brazil", "iShares MSCI Brazil ETF")
ILF = Proxy("ILF", "Latin America 40", "iShares Latin America 40 ETF")
EWW = Proxy("EWW", "Mexico", "iShares MSCI Mexico ETF")
SPY = Proxy("SPY", "US large caps", "SPDR S&P 500 ETF Trust")

REGIONS: dict[str, Region] = {r.key: r for r in (
    Region("oceania", "Oceania", ("asx",), EWA, us_lag=True, feed="asia",
           keywords=("australia", "asx", "sydney", "rba", "aussie", "new zealand")),
    Region("asia", "Asia", ("tse", "hkex", "sse", "krx", "nse"), AAXJ, members=(EWJ, FXI, EWH, EWY, INDA), us_lag=True, feed="asia"),
    Region("europe", "Europe", ("lse", "xetra", "euronext"), VGK, members=(EWU, EWG, EWQ), sectors=(EUFN,), feed="europe"),
    Region("africa", "Africa", ("jse",), EZA, feed="world",
           keywords=("south africa", "johannesburg", "jse", "rand", "africa", "nigeria", "egypt", "kenya")),
    Region("south_america", "South America", ("b3",), EWZ, members=(ILF,), feed="world",
           keywords=("brazil", "brasil", "sao paulo", "bovespa", "ibovespa", "petrobras", "argentina", "chile", "colombia", "peru",
                     "latin america", "lula")),
)}
MEXICO_KEYWORDS = ("mexico", "mexican", "peso", "pemex")


def region_for(key: str, include_mexico: bool = False) -> Region:
    r = REGIONS[key]
    if key == "south_america" and include_mexico:  # emerging-market proxy: Mexico City joins the South America digest
        from dataclasses import replace
        return replace(r, exchanges=r.exchanges + ("bmv",), members=r.members + (EWW,), keywords=r.keywords + MEXICO_KEYWORDS)
    return r


def proxies_of(r: Region) -> list[Proxy]:
    return [r.headline, *r.members, *r.sectors]
