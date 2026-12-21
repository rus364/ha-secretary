# Secretary for Home Assistant

Secretary is a Home Assistant integration in development. The goal is to check schedules and prepare meetings, email and tasks across Google and Yandex accounts. Home Assistant manages access, voice assistants can request work, and the account owner reviews proposed actions in a private Telegram chat.

**Development status** — This repository contains early Python modules. There is no installable release yet. Never enter credentials into a development checkout or an issue.

## User experience

Ask for a shared 45-minute opening, choose a time and ask Secretary to invite someone. If multiple people have the same name, Secretary asks which person to invite. If availability cannot be read, the assistant reports the gap in coverage. The owner sees the organizer account, recipients, meeting details and any conflicts before choosing whether to proceed.

The planned settings include a choice of calendars, contacts, mail and tasks for each account. English and Russian are the initial languages. Secretary should be able to use Russian while the Home Assistant interface stays in English.

## Integration boundaries

- Use Home Assistant config entries, Application Credentials and OAuth sessions. Keep provider authorization separate from permission to expose data to a voice assistant.
- Offer standard calendar and to-do entities for dashboards and automations. Combine views locally without copying events between accounts.
- Expose four Assist operations for search, availability, preparation and status. Only a separate approval handler may execute a pending external action.
- Keep Telegram bindings, provider accounts, local addresses and installation details out of the repository. Use synthetic data in fixtures and bug reports.

## Development

The initial target is Home Assistant Core 2026.12.3. The Python modules under `custom_components/secretary/` are prototypes for calendar calculations, authentication and Yandex access. Their contracts still need to be verified with the providers.

Run the offline planner checks from the repository root with `python3 -m unittest discover -s tests`. They require no accounts or network access. Track work in [GitHub Issues](https://github.com/rus364/ha-secretary/issues).
