"""Secretary output for messages, voice responses and menus, independent of HA forms."""

LANGUAGES = ("follow", "en", "ru")

ENGLISH = {
    "welcome": "How can I help?",
    "accounts": "Accounts",
    "agenda": "Combined agenda",
    "untitled": "Untitled event",
    "denied": "Calendar access was denied. Check the account and sharing permissions.",
    "partial": "Calendar coverage is incomplete. Free time could not be confirmed.",
    "stale": "Calendar data is out of date. Refresh before checking free time.",
    "rate_limited": "Too many calendar requests. Try again later.",
    "no_accounts": "Add an account in Secretary settings to get started.",
    "no_access": "Ask the owner to check your access in Secretary settings.",
    "invalid_email": "Check the email address and try again.",
    "bad_interval": "Choose up to 62 days and a duration of 1 to 1440 minutes.",
    "missing_time": "Check the event start and end times.",
    "contact_server": "Can't read contacts. Check the connection and try again.",
    "mail_error": "Can't read mail. Check the connection and try again.",
    "expired": "This session or code expired. Start sign-in again.",
    "reauth_required": "Access expired or was revoked. Check the app and reconnect.",
    "identity_error": "Could not verify the original account. Reconnect with the same account and allow identity access.",
    "detached": "Check that the service and account are loaded and linked. Delete an orphan account entry before connecting again.",
    "unavailable": "Could not contact the provider. Try again later.",
    "app_missing": "Application Credentials are missing or changed. Check the provider prefix and reconnect.",
    "invalid_response": "Unexpected provider response. Check the registration and try again.",
    "invalid_scope": "Check that the app and account allow all requested permissions.",
    "partial_send": "Some recipients were rejected. Check delivery before resending.",
}

RUSSIAN = {
    "welcome": "Чем могу помочь?",
    "accounts": "Аккаунты",
    "agenda": "Общее расписание",
    "untitled": "Событие без названия",
    "denied": "Нет доступа к календарю. Проверьте аккаунт и права доступа.",
    "partial": "Получены неполные данные. Не удалось подтвердить свободное время.",
    "stale": "Данные календаря устарели. Обновите их перед проверкой свободного времени.",
    "rate_limited": "Слишком много запросов к календарю. Попробуйте позже.",
    "no_accounts": "Для начала добавьте аккаунт в настройках Secretary.",
    "no_access": "Попросите владельца проверить ваши права в настройках Secretary.",
    "invalid_email": "Проверьте адрес электронной почты и повторите попытку.",
    "bad_interval": "Выберите период до 62 дней и длительность от 1 до 1440 минут.",
    "missing_time": "Проверьте время начала и окончания события.",
    "contact_server": "Не удалось прочитать контакты. Проверьте подключение аккаунта.",
    "mail_error": "Не удалось прочитать почту. Проверьте подключение аккаунта.",
    "expired": "Срок действия сеанса или кода истёк. Начните вход заново.",
    "reauth_required": "Доступ истёк или был отозван. Проверьте приложение и войдите снова.",
    "identity_error": "Не удалось проверить исходный аккаунт. Войдите в тот же аккаунт и разрешите доступ к данным профиля.",
    "detached": "Проверьте, что сервис и аккаунт загружены и связаны. Удалите запись без связанного профиля перед повторным подключением.",
    "unavailable": "Не удалось связаться с провайдером. Повторите попытку позже.",
    "app_missing": "Учётные данные приложения изменились или отсутствуют. Проверьте префикс провайдера и войдите снова.",
    "invalid_response": "Неожиданный ответ провайдера. Проверьте регистрацию приложения и повторите попытку.",
    "invalid_scope": "Проверьте доступность запрошенных прав для приложения и аккаунта.",
    "partial_send": "Часть адресатов отклонена. Проверьте доставку перед повтором.",
}


def message(key: str, preference: str, ha_language: str) -> str:
    """Resolve Follow at delivery time, including regional HA language codes."""
    if preference == "follow":
        preference = ha_language.lower().replace("_", "-").split("-", 1)[0]
    if preference == "ru" and key in RUSSIAN:
        return RUSSIAN[key]
    return ENGLISH[key]
