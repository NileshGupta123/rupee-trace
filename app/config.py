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
    groq_api_key: str = os.getenv("GROQ_API_KEY", "").strip()
    telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    # ntfy.sh needs no account. The topic name works like a password, so keep it long and random.
    ntfy_topic: str = os.getenv("NTFY_TOPIC", "").strip()
    ntfy_server: str = os.getenv("NTFY_SERVER", "https://ntfy.sh").strip().rstrip("/")
    # The model that routes questions in Ask the Ledger. Override with GROQ_MODEL.
    groq_model: str = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"


settings = Settings()