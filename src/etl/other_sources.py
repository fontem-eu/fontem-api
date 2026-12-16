"""The sources the platform uses outside the graph loaders, described like a
loader's DESCRIPTION so the public data sources page can credit them too.

The loaders describe themselves in their own modules (registry.py reads
them). These come in other ways: the statistics sync behind Atlas
(src/stats_etl), the currency service, the share-price fetcher, the
Wikidata relay, and files and lists the API reads directly. Each entry
names where its data is used and how it gets there; the references are
from the sources' own pages (read 2026-10-29), and a field a source
states nothing about is left out rather than guessed.

``producer`` here is an identifier for the page, not an event producer:
none of these writes to the event log under that name.
"""
from __future__ import annotations

from src.etl.data_description import DataDescription

_EUROSTAT_NOTICE = "https://ec.europa.eu/eurostat/help/copyright-notice"

OTHER_SOURCES: tuple[DataDescription, ...] = (
    DataDescription(
        producer="stats_eurostat",
        label="EU Regional Statistics (Eurostat)",
        theme="statistics",
        summary="Population, economy, labour, health and other statistics for every EU region.",
        update_freq="daily or weekly check, by dataset",
        use=(
            "The statistics behind Atlas maps and regional comparisons, and the "
            "government budgets, GDP, balance sheets and prices behind tax "
            "questions: 49 Eurostat datasets, read through Eurostat's "
            "dissemination API into the statistics database, each re-read when "
            "Eurostat updates it."
        ),
        references=(
            {
                "name": "Eurostat database, dissemination API",
                "publisher": "Eurostat",
                "url": ("https://ec.europa.eu/eurostat/web/user-guides/data-browser/"
                        "api-data-access/api-introduction"),
                "licence": ("Eurostat copyright notice: reuse authorised provided the source "
                            "is acknowledged"),
                "licence_url": _EUROSTAT_NOTICE,
            },
        ),
    ),
    DataDescription(
        producer="stats_gisco_nuts",
        label="Region Boundaries (GISCO)",
        theme="statistics",
        summary="The shapes of the EU's regions, for maps.",
        update_freq="with each NUTS revision",
        use=(
            "The region shapes Atlas draws: GISCO's NUTS 2024 boundaries at 1:10 "
            "million, stored in the statistics database and replaced when a new "
            "NUTS version is published."
        ),
        references=(
            {
                "name": "GISCO NUTS 2024 boundaries (1:10 million)",
                "publisher": "Eurostat (GISCO)",
                "url": "https://ec.europa.eu/eurostat/web/gisco/geodata/statistical-units",
                "licence": ("GISCO geodata terms: non-commercial use, the source acknowledged "
                            "with the EuroGeographics notice"),
                "licence_url": "https://ec.europa.eu/eurostat/web/gisco/geodata/statistical-units",
                "citation": "© EuroGeographics for the administrative boundaries",
            },
        ),
    ),
    DataDescription(
        producer="stats_wid",
        label="Wealth Distribution (WID.world)",
        theme="statistics",
        summary="How wealth is shared within each EU member state, down to the top 0.001%.",
        update_freq="weekly check",
        use=(
            "The wealth tab of member-state pages: WID.world's bulk files for "
            "each member state, read by the statistics sync."
        ),
        references=(
            {
                "name": "World Inequality Database (WID.world)",
                "publisher": "World Inequality Lab (Paris School of Economics)",
                "maintainer": "World Inequality Lab, info@wid.world",
                "url": "https://wid.world/",
            },
        ),
    ),
    DataDescription(
        producer="ecb",
        label="European Central Bank",
        theme="statistics",
        summary="Household wealth by group in the euro area, and the euro exchange rates.",
        update_freq="daily (exchange rates), quarterly (wealth accounts)",
        use=(
            "The household wealth on member-state pages (Distributional Wealth "
            "Accounts), and the euro reference rates that convert contract values "
            "into euro. Read through the ECB Data Portal: the rates daily by the "
            "currency service, the wealth accounts by the statistics sync."
        ),
        references=(
            {
                "name": ("ECB Data Portal: Distributional Wealth Accounts (DWA); euro "
                         "foreign exchange reference rates (EXR)"),
                "publisher": "European Central Bank",
                "url": "https://data.ecb.europa.eu/",
                "licence": ("ECB disclaimer and copyright: free use of the information, "
                            "reproduced accurately"),
                "licence_url": "https://www.ecb.europa.eu/services/disclaimer/html/index.en.html",
                "citation": "The ECB must be cited as the source.",
            },
        ),
    ),
    DataDescription(
        producer="stats_oecd",
        label="Tax Revenue (OECD)",
        theme="statistics",
        summary=("How much tax each country raises, in total and from taxes on "
                 "property, net wealth and inheritance, since 1990."),
        update_freq="weekly check",
        use=(
            "Tax questions in answers and Atlas: the OECD's Global Revenue "
            "Statistics for the European countries it covers, read weekly from "
            "the OECD Data Explorer into the statistics database by the "
            "etl-oecd-tax-revenue job."
        ),
        references=(
            {
                "name": "OECD Global Revenue Statistics Database (DSD_REV_COMP_GLOBAL)",
                "publisher": "OECD",
                "url": "https://data-explorer.oecd.org/",
                "licence": ("Creative Commons Attribution 4.0 International (CC BY 4.0), "
                            "the OECD's default since 1 July 2024"),
                "licence_url": "https://www.oecd.org/en/about/oecd-open-by-default-policy.html",
                "citation": "Source: OECD, Global Revenue Statistics Database.",
            },
        ),
    ),
    DataDescription(
        producer="stats_undp",
        label="Human Development Index (UNDP)",
        theme="statistics",
        summary=("How developed each country is in health, schooling and "
                 "income per head, as one index from 0 to 1, since 1990."),
        update_freq="daily check, a new report about once a year",
        use=(
            "The development figure on the countries page: the Human "
            "Development Report's composite-indices file, read into the "
            "statistics database by the statistics sync for the European "
            "countries the store keys."
        ),
        references=(
            {
                "name": "Human Development Report: composite indices time series",
                "publisher": ("United Nations Development Programme (UNDP), "
                              "Human Development Report Office"),
                "url": "https://hdr.undp.org/data-center/documentation-and-downloads",
                "licence": "Creative Commons Attribution 3.0 IGO (CC BY 3.0 IGO)",
                "licence_url": "https://creativecommons.org/licenses/by/3.0/igo/",
                "citation": "Source: UNDP, Human Development Report.",
            },
        ),
    ),
    DataDescription(
        producer="stats_taxobs",
        label="Tax Havens and Effective Tax Rates (EU Tax Observatory)",
        theme="statistics",
        summary=("Wealth held offshore by each country's residents, profits "
                 "shifted to tax havens and the tax lost, and how much tax "
                 "capital, labour and profits actually pay."),
        update_freq="weekly check",
        use=(
            "Tax questions in answers and Atlas: three country files of the "
            "Atlas of the Offshore World (offshore financial wealth, profit "
            "shifting, effective tax rates), read weekly into the statistics "
            "database by the etl-tax-observatory job."
        ),
        references=(
            {
                "name": "Atlas of the Offshore World",
                "publisher": "EU Tax Observatory",
                "url": "https://atlas-offshore-world.org/",
                "citation": ("Faye, Godar, Moura, Zucman (2025), Offshore Financial "
                             "Wealth 2001-2023; Torslov, Wier, Zucman, Gidron (2024), "
                             "Profit Shifting by Multinational Enterprises; Bachas, "
                             "Moriana-Armendariz (2024), Effective Tax Rates on Capital "
                             "and Labor 1965-2021. EU Tax Observatory, "
                             "atlas-offshore-world.org."),
            },
        ),
    ),
    DataDescription(
        producer="frankfurter",
        label="Exchange Rates (Frankfurter)",
        theme="statistics",
        summary="Exchange rates for currencies the ECB does not publish.",
        update_freq="daily",
        use=(
            "A fallback in the currency service for the currencies of some "
            "contracts that the ECB does not quote (the Moldovan leu, the "
            "Ukrainian hryvnia and others), so their values convert into euro."
        ),
        references=(
            {
                "name": "Frankfurter exchange-rate API",
                "publisher": "Line of Flight",
                "maintainer": "Hakan Ensari",
                "url": "https://frankfurter.dev/",
                "licence": ("Software under the MIT License; the rates stay under their "
                            "providers' terms"),
                "licence_url": "https://frankfurter.dev/license/",
            },
        ),
    ),
    DataDescription(
        producer="share_prices",
        label="Share Prices",
        theme="securities",
        summary="End-of-day share prices of listed companies.",
        update_freq="daily",
        use=(
            "The price history of listed companies: end-of-day prices "
            "downloaded daily with the yfinance library to storage, served by "
            "the API."
        ),
        references=(
            {
                "name": "Yahoo Finance",
                "publisher": "Yahoo",
                "url": "https://finance.yahoo.com/",
                "licence": "Yahoo Terms of Service",
                "licence_url": "https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html",
            },
            {
                "name": "yfinance",
                "publisher": "Ran Aroussi and contributors (not affiliated with Yahoo)",
                "maintainer": "Ran Aroussi",
                "url": "https://github.com/ranaroussi/yfinance",
                "licence": "Apache License 2.0",
                "licence_url": "https://github.com/ranaroussi/yfinance/blob/main/LICENSE.txt",
            },
        ),
    ),
    DataDescription(
        producer="wikidata",
        label="Wikidata (community-edited)",
        theme="reference",
        summary=("A mirror of Wikidata, the encyclopedia's open database: people, "
                 "organisations, places, events, laws and programmes, with their dates "
                 "and links."),
        coverage=("Community-edited: anyone can change it, and it is not an official "
                  "record. Wikidata's items and their direct statements (no qualifiers "
                  "or references), labels in the EU languages, kept current within the "
                  "hour."),
        update_freq="continuous",
        answers=(
            "When was the Global Gateway launched",
            "On what date was the Schuman Declaration made",
            "When was the 2024 Moldovan presidential election held",
            "What kind of thing is an organisation and which country is it in",
        ),
        use=(
            "Names in other languages, identifiers and links for the entities "
            "we hold, and background on everything else (what something is, when "
            "it began or happened, where), kept current by following Wikidata's "
            "stream of edits and re-reading each changed item into our triple store."
        ),
        store="rdf",
        caution=("Community-edited data: use it for context (what something is, when it "
                 "began or happened, who or where), never for a figure or a verdict that "
                 "rests on one. Take numbers from official statistics, and say the "
                 "context comes from Wikidata."),
        references=(
            {
                "name": "Wikidata",
                "publisher": "Wikimedia Foundation and the Wikidata community",
                "url": "https://www.wikidata.org/",
                "licence": "CC0 1.0 (structured data)",
                "licence_url": "https://www.wikidata.org/wiki/Wikidata:Licensing",
            },
            {
                "name": "Wikimedia EventStreams (recentchange)",
                "publisher": "Wikimedia Foundation",
                "url": ("https://wikitech.wikimedia.org/wiki/Event_Platform/"
                        "EventStreams_HTTP_Service"),
            },
        ),
    ),
    DataDescription(
        producer="geoip",
        label="IP Geolocation (DB-IP)",
        theme="reference",
        summary="The country an IP address is registered in, and its approximate city.",
        update_freq="monthly releases, refreshed occasionally",
        use=(
            "Picks the site's language for a first-time visitor from the "
            "country of their IP address, and estimates their region (NUTS 3) "
            "so search can rank results near them, both read from DB-IP's free "
            "databases shipped with the API. The address is neither logged nor "
            "stored."
        ),
        references=(
            {
                "name": "IP to Country Lite",
                "publisher": "DB-IP",
                "url": "https://db-ip.com/db/download/ip-to-country-lite",
                "licence": "CC BY 4.0",
                "licence_url": "http://creativecommons.org/licenses/by/4.0/",
                "citation": "IP Geolocation by DB-IP",
            },
            {
                "name": "IP to City Lite",
                "publisher": "DB-IP",
                "url": "https://db-ip.com/db/download/ip-to-city-lite",
                "licence": "CC BY 4.0",
                "licence_url": "http://creativecommons.org/licenses/by/4.0/",
                "citation": "IP Geolocation by DB-IP",
            },
        ),
    ),
    DataDescription(
        producer="iso_codes",
        label="Country Codes (ISO 3166)",
        theme="reference",
        summary="Country names and codes.",
        update_freq="with each release of the library",
        use=(
            "Converts between two- and three-letter country codes and names "
            "across the platform, through the pycountry library and the Debian "
            "iso-codes data it ships."
        ),
        references=(
            {
                "name": "pycountry",
                "publisher": "pycountry project",
                "maintainer": "Christian Theune (author), Nate Schimmoller (maintainer)",
                "url": "https://github.com/pycountry/pycountry",
                "licence": "LGPL-2.1",
                "licence_url": "https://github.com/pycountry/pycountry/blob/main/LICENSE.txt",
            },
            {
                "name": "iso-codes",
                "publisher": "Debian iso-codes team",
                "url": "https://salsa.debian.org/iso-codes-team/iso-codes",
                "licence": "LGPL-2.1-or-later",
                "licence_url": ("https://salsa.debian.org/iso-codes-team/iso-codes/-/raw/main/"
                                "REUSE.toml"),
            },
        ),
    ),
    DataDescription(
        producer="crawler_ranges",
        label="Crawler IP Ranges",
        theme="reference",
        summary="The IP addresses search engines and AI assistants read the web from.",
        update_freq="every 12 hours",
        use=(
            "Lets search engines and AI assistants past the EU access gate, "
            "verified by IP address against each operator's published list "
            "(Common Crawl by its reverse DNS)."
        ),
        references=(
            {"name": "Google crawler and fetcher IP ranges", "publisher": "Google",
             "url": ("https://developers.google.com/crawling/docs/crawlers-fetchers/"
                     "verify-google-requests")},
            {"name": "Bingbot IP ranges", "publisher": "Microsoft Bing",
             "url": "https://www.bing.com/toolbox/bingbot.json"},
            {"name": "DuckDuckBot IP addresses", "publisher": "DuckDuckGo",
             "url": "https://duckduckgo.com/duckduckbot.json"},
            {"name": "Applebot IP ranges", "publisher": "Apple",
             "url": "https://search.developer.apple.com/applebot.json"},
            {"name": "OpenAI crawler IP ranges", "publisher": "OpenAI",
             "url": "https://developers.openai.com/api/docs/bots"},
            {"name": "Perplexity crawler IP ranges", "publisher": "Perplexity",
             "url": "https://www.perplexity.com/perplexitybot.json"},
            {"name": "Claude outbound IP addresses", "publisher": "Anthropic",
             "url": "https://platform.claude.com/docs/en/api/ip-addresses"},
        ),
    ),
)
