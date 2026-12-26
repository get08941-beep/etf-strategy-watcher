# ETF & Market Signal Watcher (GitHub Actions + NTFY)

Zero-dependency Python 3.12 quantitative market signal monitor running on **GitHub Actions** (free unlimited minutes on public repositories) with push notifications via **ntfy**.

## Privacy Architecture
- This repository contains **only generic monitoring code** — no holdings, no share counts, no target prices, and no notification topics are stored in git.
- All personal configuration is injected at runtime from encrypted **GitHub Repository Secrets**:
  - `PORTFOLIO_CONFIG_B64`: Base64-encoded JSON configuration (see `portfolio.example.json` for schema).
  - `NTFY_TOPIC`: Private ntfy topic name.
  - `NTFY_TOKEN` *(optional)*: Access token for authenticated ntfy servers.
- When `GITHUB_ACTIONS=true`, stdout prints only redacted status codes (no portfolio values, tickers, or message contents), and deduplication keys in `alert_state.json` are SHA-256 hashed.
