"""API-free collection for a daily-only Telegram channel."""
import os


def deferred_translation_enabled():
    return (os.environ.get('NEWS_SELECT_BEFORE_TRANSLATE', '1') == '1'
            and os.environ.get('NEWS_TELEGRAM_ALERTS_ENABLED', '0') != '1'
            and os.environ.get('EMAIL_DIGEST_ENABLED', 'false').lower() not in ('1', 'true', 'yes', 'on'))
