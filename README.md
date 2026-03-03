# Retail Location Validation Agent

A three-phase funnel tool that determines whether a business operates brand-owned retail locations where consumers can shop in person, and estimates their annual in-person revenue. Built for Shopify Point of Sale sales-team outreach.

## Quick Start

```bash
pip install -r requirements.txt

# Single business
python validate_retail.py "Allbirds" "allbirds.com"

# Batch mode
python validate_retail.py --batch input.csv -o results.csv
```

## How It Works

### Phase 1 — Product Eligibility Screen
Visits the website, identifies products sold, and filters out businesses with Shopify Payments–prohibited products (tobacco, firearms, cannabis, etc.).

### Phase 2 — Retail Location Verification
For eligible businesses, scans 20+ subpages (`/pages/locations`, `/pages/stores`, `/pages/contact`, etc.) looking for brand-owned retail locations. Distinguishes brand-owned stores from third-party stockists/dealers and validates each address.

### Phase 3 — Revenue Prediction
For businesses with verified retail locations, estimates annual in-person revenue using:

```
[Locations] × [Sq Ft] × [Industry Benchmark $/sqft] × [Traffic Multiplier]
```

Industry benchmarks range from $350/sqft (art galleries) to $1,500/sqft (luxury/jewelry).

## Input Format (Batch Mode)

CSV with two columns (no header required):

```csv
Allbirds,allbirds.com
Warby Parker,warbyparker.com
Glossier,glossier.com
```

## Output Format

CSV with these columns:

| Column | Description |
|--------|-------------|
| Name | Business name |
| Website | Domain evaluated |
| Number of Retail Locations | Integer (0 if eliminated) |
| Predicted Revenue | Revenue range with confidence level |
| Product Type | Brief product description |
| Reasoning | Full audit trail of pages checked and decisions |

## Requirements

- Python 3.10+
- `requests`, `beautifulsoup4`, `lxml`
