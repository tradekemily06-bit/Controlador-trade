# Economic calendar source contract

The calendar is a separate official-event data stream, not a copy of the news headline feed.

## Runtime contract

The standalone runtime accepts an injected `EconomicCalendarPollingWorker`. Its service accepts only host-configured source IDs whose trust tier is exactly `OFFICIAL_PRIMARY`, with explicit publisher host allowlists. Commentary and general media sources cannot be configured as economic-calendar authorities.

Each source adapter must return normalized event payloads with:

- stable publisher event ID and official source URL;
- event title, country and affected currency where supplied;
- scheduled timestamp or explicit `DATE_ONLY` precision;
- observation timestamp;
- impact and event status;
- actual, consensus, previous and revised-previous values when the publisher supplies them;
- explicit units and scale where known.

Unknown values must remain null. A source adapter must not infer a missing consensus, actual value, timezone, unit or event impact. A revision is a new immutable observation, not an in-place edit.

## Worker and storage behavior

- Fetchers are injected by the host and must map only to a source already present in the trusted configuration.
- The polling worker isolates failures by source, records last-success state and does not stop healthy sources when another publisher is unavailable.
- The SQLite store is single-runtime/single-host. A production multi-replica deployment needs a shared durable backend and lease coordination.
- The cached calendar context is read-only and freshness-aware. A missing, stale or partially configured source must not be reported as a complete live global calendar.
- Calendar events provide timing/context evidence only. They do not independently determine buy/sell direction, probability of profit or permission to execute.

## Official publisher starting points

These are official publisher pages to use when building a host adapter. They are not proof that a production fetcher has been implemented or validated:

- [Federal Reserve FOMC calendars](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)
- [U.S. Bureau of Labor Statistics release calendar](https://www.bls.gov/schedule/news_release/)
- [U.S. Bureau of Economic Analysis release schedule](https://www.bea.gov/news/schedule)
- [European Central Bank calendar](https://www.ecb.europa.eu/press/calendars/html/index.en.html)
- [Bank of England calendar](https://www.bankofengland.co.uk/news)
- [Bank of Canada market notices and announcements](https://www.bankofcanada.ca/press/)
- [Banco Central do Brasil publications and calendars](https://www.bcb.gov.br/)

## Release acceptance still required

Before calling the calendar complete, each source must pass real-host fetch, timestamp/timezone validation, event/revision deduplication, actual/consensus/previous value validation, freshness checks, source-outage tests and agreement with the official publisher's current schedule. The present repository supplies the ingestion contract and polling worker; it does not claim that every listed institution already has a live adapter.
