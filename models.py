from pydantic import BaseModel, HttpUrl


class ScrapeRequest(BaseModel):
    url: HttpUrl
    timeout: int = 60  # seconds — applies to both HTTP fast-path and browser operation
