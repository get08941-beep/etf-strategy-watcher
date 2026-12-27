# ETF & Market Signal Watcher (GitHub Actions + NTFY / Apprise)

Python 3.12 quantitative market signal monitor running on **GitHub Actions** (free unlimited minutes on public repositories) with multi-tier market data fallbacks and push notifications via **ntfy** + optional **Apprise** failover.

## Integrated Open-Source Modules
- **[`ranaroussi/yfinance`](https://github.com/ranaroussi/yfinance)** (`requirements.txt`): Lazy-loaded fallback data fetcher (`curl_cffi` TLS impersonation) triggered automatically if direct Yahoo chart calls hit HTTP 429 or transient errors.
- **[`FinMind/FinMind`](https://github.com/FinMind/FinMind)** (open REST API): Free Taiwan ETF daily price third-tier fallback (`TaiwanStockPrice`) plus daily 3-institutional-investor net buy/sell summary (`TaiwanStockInstitutionalInvestorsBuySell`) in `daily` / `test` mode.
- **[`caronc/apprise`](https://github.com/caronc/apprise)** (`requirements.txt`): Optional multi-channel notification mirror and failover (`tgram://`, `discord://`, `mailto://`, etc.) configured via `APPRISE_URLS`.
- **[`astral-sh/setup-uv`](https://github.com/astral-sh/setup-uv)** (`v10.4.2`): Fast cached Python wheel installation in GitHub Actions so 5-minute intraday crons stay fast.
- **[`nick-fields/retry`](https://github.com/nick-fields/retry)** (`v4.0.0`) + `if: failure()` alert: Automatic step retry on transient API/network glitches and zero-leak workflow failure alerts.

## Privacy Architecture
- This repository contains **only generic monitoring code** — no holdings, no share counts, no target prices, and no notification topics/URLs are stored in git.
- All personal configuration is injected at runtime from encrypted **GitHub Repository Secrets**:
  - `PORTFOLIO_CONFIG_B64`: Base64-encoded JSON configuration (see `portfolio.example.json` for schema).
  - `NTFY_TOPIC`: Private ntfy topic name.
  - `NTFY_TOKEN` *(optional)*: Access token for authenticated ntfy servers.
  - `APPRISE_URLS` *(optional)*: One or more newline/comma-separated Apprise notification URLs for backup/mirror delivery.
  - `FINMIND_TOKEN` *(optional)*: Free FinMind API token to raise hourly rate limits.
- When `GITHUB_ACTIONS=true`, stdout prints only redacted status codes (no portfolio values, tickers, or message contents), third-party library logs are silenced, and deduplication keys in `alert_state.json` are SHA-256 hashed.
