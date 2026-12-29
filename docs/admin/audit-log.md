# Audit Log

> 🔒 **Admin only.** The audit log is an administrator page, at **Audit log** in the top menu (`/admin/audit`).

The audit log records who changed Lumen's configuration, what they changed and when: users, groups, projects, keys, coins, models, consent, `config.yaml` and system maintenance commands, as well as users' chat deletions and their **Disable storing conversations** setting. Each change to a field is its own row, with the old and the new value. Chat rows never hold a conversation's title or text, only the setting change or how many conversations were deleted.

![Audit log page](../img/audit-log.png)

## Reading the Log

Each row represents one action and shows:

- **Details toggle (`▸`)**: click the triangle or anywhere on the row to expand and see every change made as part of that action. Only one action is open at a time; opening another closes the previous one.
- **Time**: when the action was made, in your local time. The newest actions come first. Click **Time** to show the oldest first, and click it again to switch back.
- **Who**: the user who made the change, linking to their profile, or **System** for changes Lumen made itself (at startup, when `config.yaml` is reloaded, in background jobs and in operator commands).
- **Target**: the kind of thing the action affected: `user`, `project`, `group`, `key`, `model`, `config` or `system`.
- **ID**: which one. It shows the current name, linking to its page, for example a user's name or a model's name, or a count when an action touched several targets (each target is shown inside the expanded details). For a `config` change it shows the top-level section of `config.yaml`, and for a `system` change the component (`database`, `stats` or an aggregate name). The funnel button next to it shows only the changes to that thing, and the clipboard button copies its ID.
- **Action**: a short human-readable summary of what happened (such as **User signed up**, **User login**, **Model access changed**, **API key created**, **Config saved** or **Config reloaded**), with the change count when more than one field changed.

Expanding a row shows every changed field with its **Key**, **Old value**, **New value**, and **Note** (plus **Target** and **ID** when an action spans several objects). Click any **Key** to filter by that key. Each value is blank when there was none, for example the old value of something just created. Users, projects and groups in a value link to their pages. Secrets and free text are never shown, only `(set)`, `(changed)` or `(cleared)`. **Note** carries extra context when present, such as `auto-join`, `reload`, or `web` / `api` for consent.

The log stores users by their ID only, never by name or email. Names are looked up when you view the page, so a renamed user shows their current name. Something deleted since then shows as **deleted project**, **deleted group**, **deleted key** or **deleted model**.

A save in the config editor is one `config save` action by the admin, with one change per setting it changed and per model field (for example `model` · `m1` · `input_cost_per_million`). When Lumen reloads `config.yaml` a few seconds later, it records a **System** `config.yaml reload` action with the note `reload`. That action lists the changed settings and what the model sync changed in the database: model fields, endpoints, aliases and created models. So every change made in the config editor appears twice, once by the admin and once by **System**. Each replica reloads `config.yaml` on its own, so with several replicas the changed settings are listed once per replica. Model changes are listed once: replicas sync the models one at a time, and a later one finds nothing left to change. The model sync when Lumen starts and in `flask init-db` is a `config.yaml sync` action, with the note `startup` or `init-db`. An endpoint is named by its URL without user info, query or fragment, for example `endpoints[https://host/v1].model`, or by its position when a URL cannot be shown that way or two endpoints share it. An action with a single change is shown as that one row, with the action's note, and one that changed nothing is not recorded. A setting that was removed has a blank value, and one set to nothing shows as `null`. Email addresses are never recorded. The `admins`, `app.email_themes` and `app.dev_user` settings show only `(changed)`. An address anywhere else is either hidden the same way or replaced by `(email)`, and a model whose name holds one has a blank **ID**. Lowering a key type's maximum TTL records one `max TTL clamp` action with an `expires_at` change for each key it shortened. `flask reassign-model` records `reassigned to` on the old model (with note `partial` if an error interrupts it after moving data). Operator maintenance commands record `system` rows when they make changes: `flask upgrade` records schema revisions and backfilled aggregates, `flask backfill-aggregate` records the refreshed month range, and `flask check-stats --fix` records how many rows were repaired. OAuth consent approvals and denials are recorded as `oauth_consent`, OAuth authorization-code replay revocations as `revoked_at` (`OAuth code replay`), initial coin balances on first login as `coins_left` (`initial balance`), and display-name updates from the identity provider as `name: (changed)` (never the name itself).

## Actions

One action can change several things. For example, a new user's first login adds them to their auto-join groups, and a `config.yaml` reload can change a rate limit and a model price at once. Every action is listed as one summary row:

- Click the triangle in front of a row (or anywhere on the row, or press Enter or Space on the triangle button) to expand its details below it. Click again to collapse it.
- Only one action is expanded at a time: opening another row automatically closes the currently open row.

The page is paged by action: **Display 25 actions** shows 25 actions, however many changes they have.

On a phone, each row is shown as a list of its fields, and the expanded details of an action are marked by a bar on their left. The column headers are hidden there, so a **Newest first** / **Oldest first** button above the log switches the order instead of **Time**.

## Filtering

Pick filters and click **Apply**. Filters combine: a change must match all of them. An action is listed when the action itself or any of its changes matches, and it is listed whole. When a filter matches inside an action's details (a sub-item change, **Key**, **Value names user**, or **Key or value contains**), the first matching action expands automatically so the found item is shown in full, with matching changes marked **match** and the others greyed out.

| Filter | Shows |
|---|---|
| Target | Changes to one kind of thing. Pick one to filter by an ID too: a user, project or group (type a name and pick it), a key (paste its ID), a model (pick it), a `config.yaml` section (type the start of its name, for example `rate_limiting`) or a `system` component (for example `database` or `stats`). |
| Who | Changes made by one user (type a name or email and pick it from the list), or by **System**. |
| Key | Changes to one field, for example `input_cost_per_million`. The list offers the keys in the log, leaving out keys with brackets, such as `role [user:…]` or `endpoints[0].url`; type those in full. |
| Value names user | Changes whose key, old value, new value or note names a user, for example a group owner change. |
| Key or value contains | Changes whose key, old value, new value or note contains some text. |
| From / To | Changes made on or between these days. |

For example, "the model changes made by a user" is target `model` with that user under **Who**, and "what was done to a user" is target `user` with that user as the ID. A user's profile page links to both: **Audit log: changes by this user** and **Audit log: changes to this user**.

The filters are kept in the page address, so you can bookmark or share a filtered view. **Clear filters** shows everything again.

## Append-Only

Rows are never edited or deleted. No page, API or command changes the log, and there is no retention setting. A change and its rows are written in the same transaction, so a change that fails leaves no row.

The one exception is erasing a user (`flask erase-entity`, see [Operator Commands](commands.md#erase-entity)). Erasure removes every trace of the user from the log:

- The changes to the user, and to their keys, are deleted. An action that is left with no changes is deleted too.
- The changes they made to other things show **Erased user** as **Who**.
- Mentions of them in a value or note become **Erased user**.

The only thing left is one row with target `user` and key `erased`, plus ownership changes on any surviving models (disabled and moved to **Erased user**) and groups (left without an owner) that the user owned. Erased users all look the same, so their remaining rows cannot be told apart, and filtering by an erased user's ID shows nothing.

See [Database Schema](https://github.com/ncsa/lumen/blob/main/docs/dbschema.md) for the `audit_logs` table.
