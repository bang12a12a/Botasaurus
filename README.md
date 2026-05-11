# Botasaurus Scraping API

FastAPI service sử dụng [Botasaurus](https://github.com/omkarcloud/botasaurus) để bypass Cloudflare và các anti-bot challenge.

## Endpoints

| Method | Path | Mô tả |
|--------|------|--------|
| `POST` | `/download` | Tải file từ bất kỳ URL (kể cả S3 inline-only) |
| `POST` | `/json` | Lấy JSON từ URL (bypass Cloudflare nếu cần) |
| `POST` | `/screenshot-pdf` | Chụp full-page và xuất PDF |
| `GET`  | `/health` | Health check |
| `GET`  | `/docs` | Swagger UI |

## Request body (tất cả endpoint)

```json
{
  "url": "https://example.com/file.pdf",
  "timeout": 30,
  "wait_for": null
}
```

## Ví dụ

### Download file
```bash
curl -X POST http://localhost:8000/download \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/report.pdf"}' \
  --output report.pdf
```

### Lấy JSON
```bash
curl -X POST http://localhost:8000/json \
  -H "Content-Type: application/json" \
  -d '{"url": "https://api.example.com/data.json"}'
```

### Screenshot → PDF
```bash
curl -X POST http://localhost:8000/screenshot-pdf \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com"}' \
  --output page.pdf
```

## Cài đặt & chạy

```bash
pip install -r requirements.txt
python main.py
# hoặc
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

## Rate limits (mặc định)

| Endpoint | Inbound (per IP/min) | Outbound (per domain) |
|---|---|---|
| `/download` | 10 req/min | 1 req / 2 giây |
| `/json` | 20 req/min | 1 req / 2 giây |
| `/screenshot-pdf` | 5 req/min | 1 req / 2 giây |

## Chiến lược bypass Cloudflare

1. **AntiDetectDriver** — Patched undetected-chromedriver với stealth fingerprint
2. **cf_clearance cookie** — Browser giải JS challenge, lấy cookie rồi dùng httpx replay
3. **Realistic headers** — Chrome 124 / Windows UA + sec-ch-ua headers đầy đủ
4. **Domain throttling** — Tối thiểu 2 giây giữa các request cùng domain
5. **Random delays** — Mô phỏng hành vi người dùng thật

## Cấu trúc dự án

```
botasaurus/
├── main.py           # FastAPI app
├── browser_pool.py   # Quản lý 1 Botasaurus browser instance
├── scraper.py        # Logic: download / json / pdf
├── rate_limiter.py   # Domain throttler (outbound)
├── models.py         # Pydantic models
├── utils.py          # MIME detection, filename extraction
└── requirements.txt
```
