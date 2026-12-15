# Audit Log

> 🔒 **Admin only.** The audit log is an administrator page, at **Audit log** in the top menu (`/admin/audit`).

The audit log records who changed Lumen's configuration, what they changed and when: users, groups, projects, keys, coins, models, consent and `config.yaml`, with the old and new values, as well as users' chat deletions and their **Disable storing conversations** setting. Chat rows never hold a conversation's title or text, only how many conversations were deleted.

![Audit log page](../img/audit-log.png)

## Reading the Log

Each row shows:

- **Time** — when the change was made, in your local time. The newest changes come first; click **Time** to show the oldest first, and click it again to switch back.
- **Who** — the user who made the change, linking to their profile, or **System** for changes Lumen made itself (at startup, when `config.yaml` is reloaded, background jobs, operator commands).
- **Target** — what the change affected: a user, project, group, API key, model or a `config.yaml` section. Click it to show only the changes to that target.
- **Category** — the kind of change: `user`, `group`, `project`, `key`, `coins`, `model`, `config` or `chat`.
- **Message** — what changed, as `field: old → new`. Users, projects and groups in the message link to their pages. Secrets are never shown, only `(changed)`. Text that people type is never recorded: the names and descriptions of groups and projects show only a change marker (`name: (set)`, `(changed)` or `(cleared)`), group rules only their count (`rules: 1 → 2`), and an API key's name is left out (the **Target** column shows the key's current name).

A save in the config editor shows up twice: once as the admin's `config` row, and again as a **System** `config` row when Lumen reloads the file a few seconds later, followed by one `model` row (`config.yaml sync (reload): …`) for each model the reload changed. In `config` rows a setting that was removed shows as `(unset)`, and one set to nothing as `null`. Email addresses are never recorded. The `admins`, `app.email_themes` and `app.dev_user` settings show only `(changed)`, and an address anywhere else (another setting, a model name, an alias or an endpoint URL) shows as `(email)`. Model rows also say when the change came from startup or `flask init-db`. Lowering a key type's maximum TTL adds one `key` row per key it shortened (`expires_at: … → … (max TTL lowered)`).

The log stores users by their ID only, never by name or email. Names are looked up when you view the page, so a renamed user shows their current name. Something deleted since shows as **deleted project**, **deleted group**, **deleted key** or **deleted model**.

## Filtering

Pick filters and click **Apply**. Filters combine: a row must match all of them.

| Filter | Shows |
|---|---|
| Category | Changes of one kind. |
| Who | Changes made by one user (type a name or email and pick from the list), or by **System**. |
| Target | Changes to one thing: a user or a project or group (type a name and pick it), an API key (paste its ID), a model (pick it) or a `config.yaml` section (type the start of its path, for example `rate_limiting`). |
| Message names user | Changes whose message mentions a user, for example a group owner change that names them. |
| Message contains | Changes whose message contains some text. |
| From / To | Changes made on or between these days. |

For example, "the model changes made by a user" is category `model` with that user under **Who**, and "what was done to a user" is that user as **Target**. A user's profile page has links to both: **Audit log: changes by this user** and **Audit log: changes to this user**.

The filters are kept in the page address, so you can bookmark or share a filtered view. **Clear filters** shows everything again.

## Append-Only

Rows are never edited or deleted: no page, API or command changes the log, and there is no retention setting. A change and its row are written in the same transaction, so a change that fails leaves no row.

The one exception is erasing a user (`flask erase-entity`, see [Operator Commands](commands.md#erase-entity)). Erasure removes every trace of the user from the log: the rows about them are deleted, the changes they made to other things show **Erased user** as **Who**, and mentions of them in messages become **Erased user**. The only thing left is a row saying **a user was erased**. Erased users all look the same, so their remaining rows cannot be told apart, and filtering by an erased user's ID shows nothing.

See [Database Schema](../dbschema.md) for the `audit_logs` table.
