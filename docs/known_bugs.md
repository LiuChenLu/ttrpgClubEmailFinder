# Known bugs (code differs from intent)

Places where the code at HEAD does not do what the tests or design say it
should. `docs/` describes the code as it is. Remove an entry when it is fixed.
Limits of working code are not bugs; they go in the stage doc's "Open gaps".

- **Stage 4 duplicate invites.** `discord_found` isn't deduplicated, unlike
  `email_found` (`extract_contact_info.contact_columns`).
