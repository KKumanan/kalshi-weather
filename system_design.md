# System Design Document: Kalshi Weather Arbitrage Bot (Project Nimbus)

## 1. Executive Summary

**Objective:** Build an automated, low-latency quantitative trading system in Python to trade daily weather markets (e.g., High/Low Temperatures) on the Kalshi Central Limit Order Book (CLOB).
**Strategy:** The system capitalizes on information asymmetry between generic consumer weather forecasts (city-wide averages) and the highly specific ASOS airport weather stations that Kalshi uses for official market resolution. By pulling raw, real-time NOAA/METAR gridpoint data for exact airport coordinates and comparing it to Kalshi's implied probabilities, the bot identifies and executes positive Expected Value (+EV) trades.

## 2. Tech Stack & Environment

* **Language:** Python 3.10+ (Strict typing required via `mypy`)
* **Kalshi Integration:** `kalshi_python_sync` (REST for execution), standard `websockets` or `kalshi_python_async` for live orderbook streaming.
* **Weather Data Integration:** `requests`, `aiohttp`, `python-metar` (for parsing METAR reports).
* **Math/Modeling:** `numpy`, `pandas`, `scipy`.
* **Infrastructure:** Deployed on a Linux VPS (e.g., QuantVPS), `python-dotenv` for secrets, `logging` with `RotatingFileHandler`.

## 3. Core Business Rules & Edge Constraints

*(Cursor Prompting Note: The AI must strictly adhere to these rules in the logic modules)*

1. **The Station Mapping Constraint:** DO NOT use generic city coordinates. The system must map the specific Kalshi `rules_primary` text to the exact ICAO airport code (e.g., KHOU for Houston Hobby, KNYC for Central Park).
2. **Time Horizon:** Restrict trading to **same-day contracts only**. RMSE forecast errors double on 3-day horizons, eroding the edge.
3. **The 3°F Buffer Rule:** If the NOAA gridpoint forecast is within exactly 3°F of the Kalshi contract threshold, **skip the trade**. Forecast variance makes this a coin flip.
4. **Directional Parsing:** The system must use NLP/Regex to parse "greater than" or "less than" directly from the Kalshi rules text, not the market title.
5. **No Opposing Positions:** If the bot holds "YES" on a ticker, and the weather model flips, it must exit the position. It cannot open a "NO" position on the same ticker to hedge (locks in losses).
6. **Kelly-Lite Sizing:** Position sizing formula must be implemented as: `min(0.12 * available_cash, (edge * 0.25 * available_cash) / current_price)`. Cap maximum exposure at 3 contracts per market.

## 4. System Architecture & Directory Structure

Instruct the IDE to create the following directory structure:

```text
nimbus_bot/
│
├── core/
│   ├── __init__.py
│   ├── config.py          # Loads .env variables, sets up logger
│   └── exceptions.py      # Custom error classes (e.g., StationMappingError)
│
├── data/
│   ├── __init__.py
│   ├── metar_client.py    # Fetches real-time ASOS/METAR via aviation weather APIs
│   ├── noaa_client.py     # Fetches gridpoint forecasts via api.weather.gov/points
│   └── station_map.json   # Hardcoded JSON mapping Kalshi market names to ICAO codes
│
├── model/
│   ├── __init__.py
│   ├── probability.py     # Calculates true probability using current temp, forecast, & variance
│   └── sizing.py          # Implements the Kelly-lite position sizing logic
│
├── execution/
│   ├── __init__.py
│   ├── kalshi_rest.py     # Wrapper for kalshi_python_sync (auth, placing limit orders)
│   ├── kalshi_ws.py       # WebSocket subscriber for live orderbook deltas
│   └── order_manager.py   # State machine tracking open/filled/cancelled orders
│
├── main.py                # The main asyncio event loop and orchestrator
├── requirements.txt
└── .env                   # Ignored by git; contains Kalshi keys

```

## 5. Module Specifications

### 5.1 Data Ingestion (`data/`)

* **`station_map.json`**: A dictionary where keys are Kalshi market identifiers (e.g., "CHICAGO") and values contain `{"icao": "KORD", "lat": 41.9742, "lon": -87.9073}`.
* **`noaa_client.py`**: Must hit `[https://api.weather.gov/points/](https://api.weather.gov/points/){lat},{lon}` to get the forecast grid URL, then fetch the hourly forecast. Must include robust retry logic (NOAA APIs drop connections frequently).
* **`metar_client.py`**: Fetch current observed temperatures from `[https://tgftp.nws.noaa.gov/data/observations/metar/stations/](https://tgftp.nws.noaa.gov/data/observations/metar/stations/){ICAO}.TXT`.

### 5.2 Pricing & Probability (`model/`)

* **`probability.py`**: Given the *current* METAR temperature, the *forecasted* high from NOAA, and historical variance, calculate the True Probability ($P_{true}$) of the event occurring.
* *Implementation detail:* For same-day contracts with 6 hours left, if current temp is 72°F, forecast high is 76°F, and contract threshold is >75°F, use a localized Gaussian drift to output $P_{true} = 0.85$.

### 5.3 Execution Engine (`execution/`)

* **Authentication:** Must load `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` from `.env`. The private key must be handled via RSA-PSS signature headers as per Kalshi docs.
* **Maker Strategy:** Since Kalshi does not support market orders natively, we must simulate them using Limit Orders. The bot should submit Limit Orders at specific string-formatted prices (`"0.6500"`) and float string quantities (`"10.00"`).
* **Bid-Ask Spread Parsing:** The WS stream will provide the Orderbook. The bot calculates `Edge = P_true - Book_Ask` (for buying YES). If `Edge > 0.05` (5% edge minimum) AND it passes the 3°F Buffer Rule, trigger the execution.

### 5.4 Orchestrator (`main.py`)

The orchestrator must run an asynchronous `while True:` loop:

1. **Poll Kalshi REST:** Get all active daily weather markets.
2. **Filter:** Drop any markets that are not resolving "today."
3. **Map:** Cross-reference remaining markets with `station_map.json`.
4. **Fetch Data:** Concurrently fire async requests to NOAA and METAR for all valid ICAO codes.
5. **Calculate:** Pass data to the `model` to generate $P_{true}$ for each market.
6. **Compare:** Pull the latest Top of Book (TOB) price from the `execution.kalshi_ws` stream.
7. **Execute:** If conditions are met, calculate size via `sizing.py` and fire the limit order via `kalshi_rest.py`.
8. **Sleep/Rate Limit:** Sleep for $X$ seconds to avoid hitting NOAA and Kalshi REST API rate limits.