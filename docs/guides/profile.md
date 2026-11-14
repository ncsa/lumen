# Profile & API Keys

The **Profile** page (`/profile`) shows your coin balance, spending history, model access, and your personal API keys. Below the profile card, the page is organized into tabs: **Chat & API Keys** (web chat settings and your API keys), **Projects** (only shown if you can access any projects), and **Models** (your model access). The selected tab is reflected in the URL (`/profile#chat`, `/profile#projects`, `/profile#models`), so you can bookmark or share a link to a specific tab.

![Profile page](../img/profile.png)

The same data is available as JSON from [`GET /v1/me`](api-reference.md#your-profile-v1me), with your session or a personal API key.

## Profile Card

At the top of the page, a card shows your identity and a summary of your account activity.

The left side displays your avatar (pulled from [Gravatar](https://gravatar.com) based on your email), your display name, and email address.

### Copying the User ID

Click the avatar (or focus it and press Enter/Space) to copy the ID, a UUID used in URLs and CLI commands. Admins can also copy it from another user's profile (`/admin/users/<id>/profile`) and need it to erase that user with [`flask erase-entity`](../admin/commands.md#erase-entity) `--yes`; without `--yes`, the user's email works too.

### Admin Mode

If your account is listed as an administrator, an **Admin mode** switch appears under your email address. Administrators act as normal users by default: admin pages and navigation links (Users, Config, all projects) are hidden until you turn the switch on, and turning it off returns you to normal-user permissions. The setting lasts only for your current session — logging out (or being logged out) always resets you to normal-user mode.

The right side shows six stat tiles:

| Tile | Description |
|------|------------|
| **Groups** | The groups you belong to |
| **Coins Used** | Total coins spent across all models, all time |
| **Tokens Used** | All input + output tokens across all models, all time |
| **Favorite Model** | The model you have used most |
| **Coins Available** | Your current pool balance with a progress bar (when a limit is set). Admins also get a reset button (↺) that refills the balance to its starting coins |
| **Refill Rate** | Auto-refill rate per hour and a countdown to the next refill |

### Editing a User (admins)

Admins in admin mode see an **Edit** button above the stat tiles — on their own profile and when viewing another user's profile from the admin Users page. It opens a dialog to enable/disable the account (**Active**), add or remove the user's **Groups** (see [User Groups and Access Control](../admin/config-users.md#everything-else-lives-in-the-database)), and set the user's coin pool: **Max Coins** (`-2` = unlimited, `0` = blocked) and **Refill Rate** (coins added per hour). Clearing Max Coins removes the user's own pool so it falls back to their groups or the global defaults; lowering Max Coins clamps the current balance. A user's name cannot be edited here — it comes from the login provider.

### Coin Pool Values

| Value | Meaning |
|-------|---------|
| A positive number | Coins remaining in your budget |
| **Unlimited** | No cap — you can always send requests |
| **—** | No budget has been set up for your account |
| 0 or negative | Budget exhausted; further requests are blocked until a refill or an admin grants more coins |

## Web Chat Usage

In the **Chat & API Keys** tab, a row summarizes your web chat activity:

| Column | Description |
|--------|------------|
| **Conversations** | Number of conversations you have started, all time — kept even if you delete conversations or disable storage |
| **Requests** | Total messages sent through the chat interface |
| **Tokens** | Total input + output tokens via web chat |
| **Coins** | Total coins spent on web chat |
| **Last Used** | When you most recently sent a message |

### Deleting All Conversations

Click the trash icon in the web chat table to permanently remove every conversation (and all of its messages) from your account. A confirmation dialog opens first — the deletion cannot be undone. Usage statistics (conversation count, requests, tokens, coins) are kept.

### Disabling Conversation Storage

Check **Disable storing conversations** above the web chat table if you do not want Lumen to keep a record of your web chats. Because disabling storage also deletes everything already stored, a confirmation dialog explains this before the switch takes effect; canceling the dialog leaves storage on.

While storage is disabled:

- Chat works normally — you can still hold multi-turn conversations.
- Nothing is saved: no conversations appear in the chat sidebar, and the sidebar shows a notice with a link back to this setting.
- Usage statistics, including the conversation count, are still recorded.

Turn the switch off at any time to resume storing new conversations. Previously deleted conversations cannot be recovered.

## API Keys

API keys let you access Lumen's AI models from your own code, scripts, or compatible tools — without opening a browser. They are listed in the **Chat & API Keys** tab.

### What an API Key Is

An API key is a secret token in the format `sk_...`. It identifies you to the API the same way your login session identifies you in the browser. Each key has its own usage counters, so you can track exactly how much each integration is using.

> **Important:** The key is shown **only once** when you create it. Copy it immediately — it cannot be retrieved later.

### Creating a Key

1. Click **+ New API Key** at the top of the API Keys section. A dialog opens and displays a new key in a read-only field.
2. Enter a descriptive name (e.g., `my-research-script` or `jupyter-notebook`).
3. Admins in admin mode also choose a **Key type** (see [Key Types](#key-types)); everyone else creates a normal key. Changing the type generates a new key, so choose it before you copy.
4. Choose how long the key lasts in **Expires after** (see below).
5. **Copy the key now**, with **Copy** next to it. It is not shown again.
6. Click **Save Key**. The key now appears in the table.

#### Key Types

In admin mode, the dialog has a **Key type** select. Changing it generates a new key with that type's prefix and switches the **Expires after** choices to that type's limits.

| Type | Prefix | What it can do | Expires after |
|------|--------|----------------|---------------|
| **Normal** (default) | `sk_` | Chat and the rest of the API, billed to you | Up to the maximum for normal keys (see [Key Expiry](#key-expiry)) |
| **Admin** | `sk_admin_` | The model list with token metrics, and the [admin API](api-reference.md#admin-api); never chat | Up to the maximum for admin keys, 1 week unless your administrator changed it |
| **Monitoring** | `sk_monitor_` | Only the model list with token metrics, for uptime monitors such as `scripts/monitor` | Up to the maximum for monitoring keys; by default no limit, so **Never** is allowed |

Admin and monitoring keys are never billed, but each request they make counts as a use and updates the key's last used time, even when the key type may not use that endpoint. They stop working when their owner is removed from the `admins` list (they work again if the owner is added back). See the [access matrix](api-reference.md#key-types-and-access) for every endpoint. Keys of a project or requested through OAuth are always normal keys.

#### Key Expiry

**Expires after** offers 1 day, 7 days, 30 days, 90 days, 1 year and Never, limited by the maximum your administrator set for the key's type (`api.keys.max_ttl` for normal keys, `max_admin_ttl` for admin keys, `max_monitor_ttl` for monitoring keys; see [Application settings](../admin/config-application.md#apikeys)):

- When there is a maximum, only choices up to it are shown. The maximum itself is always offered, and **Never** is not offered.
- When there is no maximum, every choice is offered, including **Never**.
- The default lifetime (`api.keys.default_ttl`) is selected, lowered to the maximum when it is longer. Without a default lifetime, the maximum is selected, or **Never** when there is no maximum.

The expiry is fixed when the key is created or its expiry is edited (see [Changing a Key's Expiry](#changing-a-keys-expiry)); if your administrator lowers the maximum, the key is shortened to it. When a key expires it is revoked automatically and stops working, like a key you revoke yourself. An expired key cannot be edited; create a new key to replace it.

### Viewing Your Keys

The API Keys table shows your active normal keys and lets you sort by name, requests, tokens, cost, last used, or expiry. Enable **Show revoked keys** to see revoked and expired keys (deactivated, usage kept). They are displayed with strikethrough and a **revoked** or **expired** badge. Hover over or focus an **expired** badge to see when the key expired. Hover over or focus a **revoked** badge to see when the key was revoked, in your local time, and who revoked it (e.g. *Revoked 10/10/2026, 2:15 PM by Jane Doe*). The name is left out when no revoker is recorded, such as for keys revoked before this was recorded or revoked automatically by an OAuth code replay. Times for keys revoked before this was recorded are approximate.

Admin and monitoring keys are listed separately, in the **Admin & Monitoring Keys** table below API Keys. It only appears when you have at least one such key, also when an admin views your profile. Its columns are:

| Column | Shows |
|--------|-------|
| **Name** | The key's name; hover over or focus it to see the key hint |
| **Purpose** | What the key type is for: *Admin API and model list* for an admin key, *Model list (uptime monitoring)* for a monitoring key |
| **Created** | When the key was created |
| **Last Used** | The last request made with the key |
| **Expires** | When the key expires, or **Never** |
| **Uses** | How many requests were made with the key |

These keys have no Tokens or Coins columns because they are never billed. The table has the same **Edit expiry**, **Rotate** and **Revoke** actions, and **Show revoked keys** and the name search apply to both tables. Dates and **Uses** sort newest or highest first on the first click.

Keys requested through a CLI or web app via [OAuth](./oauth-clients.md) show that provenance in the name tooltip (e.g. *Requested via lumen-cli by alice*); keys created with **+ New API Key** have no such note.

| Column | Description |
|--------|------------|
| **Name** | The label you chose |
| **Hint** | The key's prefix and 4 more characters (`sk_abcd`, `sk_admin_abcd`), plus its last 4 characters, for identification |
| **Requests** | Total API calls made with this key |
| **Tokens** | Total input + output tokens |
| **Coins** | Total coins spent |
| **Last Used** | Timestamp of the last API call |
| **Expires** | When the key expires, in your local time, or **Never** |
| **Actions** | Edit expiry, Rotate and Revoke buttons for active keys |

### Changing a Key's Expiry

Click **Edit expiry** on any active key, including keys requested through OAuth, to give it a new lifetime. Changing the expiry of an admin or monitoring key needs admin mode, like creating or rotating one.

1. Choose a new lifetime in **Expires after**. The choices follow the same limits as when the key was created ([Key Expiry](#key-expiry), and [Key Types](#key-types) for admin and monitoring keys), checked when you save.
2. Click **Save**. The **Expires** column shows the new expiry.

The new lifetime counts from now, not from when the key was created, so editing also renews the key. **Never** is only offered when there is no maximum. Revoked and expired keys cannot be edited.

### Rotating a Key

Click **Rotate** on any active key to replace its secret while keeping the key's name, type and usage stats. Rotating an admin or monitoring key needs admin mode, like creating one.

1. Confirm the dialog. The current key stops working immediately.
2. A dialog shows the new key **once**. Copy it, then click **Done**.
3. The table now shows the new hint, and the requests, tokens and coins counters are unchanged.

Update any code that used the old key with the new one.

### Revoking a Key

Click **Revoke** on any active key and confirm. The key is deactivated immediately — any code using it will start receiving authentication errors. Its usage history is kept and visible with **Show revoked keys**.

## Projects

If you can access any projects, a **Projects** tab lists them with their usage (requests, tokens, coins) and creation date. Each name links to the project's detail page — see the [Projects](../projects/projects.md) documentation.

## Model Access

The **Models** tab lists models available to you, including models that still need your acknowledgment. Models owned by someone else are blocked and omitted completely. Disabled, expired, and deleted models are also omitted, even when you have historical usage for them.

| Column | Description |
|--------|------------|
| **Model** | Clickable link to the model detail page |
| **Requests / Tokens / Coins / Last Used** | Your personal usage stats for that model |
| **Access** | Your current access level (see below) |
| **Status** | Health of the model's backend |

### Access Levels

| Badge | Meaning |
|-------|---------|
| **Needs consent** (warning) | Model requires a one-time acknowledgment — click to enable it |
| **Consented** (green) | You have acknowledged this model and can use it |
| **Allowed** (green) | Model is fully available to you |

### Model Status

| Badge | Meaning |
|-------|---------|
| **ok** (green) | All backends healthy |
| **degraded** (yellow) | Some backends are down but at least one is working |
| **down** (red) | No healthy backends |

Click any column header to sort the table. Use the search box to filter by model name.
