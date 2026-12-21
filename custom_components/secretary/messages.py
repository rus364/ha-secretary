"""Secretary output for messages, voice responses and menus, independent of HA forms."""

LANGUAGES = ("follow", "en", "ru")

ENGLISH = {
    "welcome": "How can I help?",
    "accounts": "Accounts",
    "no_accounts": "Add an account in Secretary settings to get started.",
    "no_access": "Ask the owner to check your access in Secretary settings.",
    "invalid_email": "Check the email address and try again.",
    "bad_interval": "Choose up to 62 days and a duration of 1 to 1440 minutes.",
    "missing_time": "Check the event start and end times.",
    "contact_server": "Can't read contacts. Check the connection and try again.",
    "mail_error": "Can't read mail. Check the connection and try again.",
    "partial_send": "Some recipients were rejected. Check delivery before resending.",
}

RUSSIAN = {
    "welcome": "Чем могу помочь?",
    "accounts": "Аккаунты",
    "no_accounts": "Для начала добавьте аккаунт в настройках Secretary.",
    "no_access": "Попросите владельца проверить ваши права в настройках Secretary.",
    "invalid_email": "Проверьте адрес электронной почты и повторите попытку.",
    "bad_interval": "Выберите период до 62 дней и длительность от 1 до 1440 минут.",
    "missing_time": "Проверьте время начала и окончания события.",
    "contact_server": "Не удалось прочитать контакты. Проверьте подключение аккаунта.",
    "mail_error": "Не удалось прочитать почту. Проверьте подключение аккаунта.",
    "partial_send": "Часть адресатов отклонена. Проверьте доставку перед повтором.",
}


def message(key: str, preference: str, ha_language: str) -> str:
    """Resolve Follow at delivery time, including regional HA language codes."""
    if preference == "follow":
        preference = ha_language.lower().replace("_", "-").split("-", 1)[0]
    if preference == "ru" and key in RUSSIAN:
        return RUSSIAN[key]
    return ENGLISH[key]
