import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass
class Settings:
    bot_token: str
    sheet_id: str
    credentials_file: str
    timezone: str = "Europe/Kyiv"


def load_settings() -> Settings:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    sheet_id = os.getenv("GOOGLE_SHEET_ID")
    creds = os.getenv("GOOGLE_CREDENTIALS_FILE", "service_account.json")

    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")
    if not sheet_id:
        raise RuntimeError("GOOGLE_SHEET_ID is missing")

    return Settings(
        bot_token=token,
        sheet_id=sheet_id,
        credentials_file=creds,
        timezone=os.getenv("TZ", "Europe/Kyiv"),
    )
