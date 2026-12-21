"""Application settings read from environment variables."""

import os

from dotenv import load_dotenv

load_dotenv()


class Settings:
    """Plain settings holder. Secrets only ever come from the environment."""

    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./rupeetrace.db")
    webhook_secret: str = os.getenv("WEBHOOK_SECRET", "").strip()
    # Optional. When set, endpoints that change data need the header X-Admin-Token.
    admin_token: str = os.getenv("ADMIN_TOKEN", "").strip()
    groq_api_key: str = os.getenv("GROQ_API_KEY", "")
    telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "")
    groq_model: str = "openai/gpt-oss-120b"


settings = Settings()