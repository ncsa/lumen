# OAuth for Client Developers

If you build a tool that needs a Lumen API key on behalf of a user, don't ask them to paste a key — run one of Lumen's two key-request flows. Both end the same way: the user sees what is being requested, signs in, approves, and your app receives a brand-new Lumen API key that you then use as a `Bearer` token (see [Connect Your Tools](./connect.md)).

Lumen mints every key itself; the plaintext is returned exactly once and Lumen keeps only a hash. `client_id` is currently a free-form label (`[A-Za-z0-9._-]{1,128}`) — there is no client registry yet, so the consent page shows your label under an **Unverified application** banner.

## Device flow (CLIs and terminal tools)

Best for anything without a browser callback. Follows the shape of RFC 8628 with small differences noted below.

1. **Request a code** (form-encoded, rate limited 500/min per IP):

   ```
   POST /oauth/device_authorization
   client_id=my-cli&name=my-cli-key&author=alice
   ```

   | Field | Meaning |
   |-------|---------|
   | `client_id` | Your application label (required) |
   | `name` | Name the user's new key will get (required) |
   | `author` | Optional free-form label shown to the approver (e.g. the OS user running the CLI): at most 128 characters, spaces allowed, no control characters (such as NUL, tab or newline); otherwise `invalid_request` |
   | `ttl` | Optional key lifetime in whole seconds; `0` means never. See [Key expiry](#key-expiry) |
   | `project` | Optional project UUID or exact project name: request a key for that project instead of a personal key. See [Project keys](#project-keys) |

   The JSON response contains `device_code`, `user_code` (`XXXX-XXXX`), `verification_uri`, `verification_uri_complete`, `expires_in` (600 s) and `interval` (5 s). Show the code and open `verification_uri_complete`; all secrets stay in POST bodies — only the short user code ever appears in a URL.

2. **Poll for the key** every `interval` seconds:

   ```
   POST /oauth/token
   grant_type=urn:ietf:params:oauth:grant-type:device_code&device_code=…&client_id=…
   ```

   While the user hasn't decided you get `400 {"error": "authorization_pending"}`. Handle:

   | Error | Meaning / what to do |
   |-------|----------------------|
   | `authorization_pending` | Keep polling |
   | `slow_down` | Poll interval must grow by 5 s |
   | `expired_token` | Request older than 10 min — start over |
   | `access_denied` | User clicked **Deny**, a [project key](#project-keys) was refused, or the approving account was deactivated — fail cleanly and show `error_description` |
   | `invalid_grant` | Unknown `device_code` / `client_id` mismatch, or a retry after claim |

   On approval you get `200 {"access_token": "sk_…", "token_type": "Bearer", "approved_by": "alice@example.edu", "expires_at": "2026-11-16T12:00:00Z"}` — store the key immediately; it is never returned again. `approved_by` tells you whose account approved, which is worth printing. Responses carry `Cache-Control: no-store`, and `/oauth/token` answers `OPTIONS` preflights with `Access-Control-Allow-Origin: *` so browser-based tools can poll it too. The `/v1` API allows cross-origin requests as well, so a browser app can use the key it gets here directly (see [CORS](api-reference.md#cors-browser-apps)).

   Once approved, the request stays claimable for 60 s (the *claim window*) so a CLI that lost a network round trip can still pick the key up; an abandoned approval simply expires and creates nothing.

3. If the user already has a key with the same `name`, the approval page requires them to tick a replace checkbox. Approving then refreshes that key instead of creating a new one: when you claim, the same key gets a new secret, which is the one you receive, and it keeps its name and usage stats. The old secret keeps working until your claim, then stops working. If the user revoked that key in the meantime, you get a new key with the same name instead. If the name is taken between approval and your poll, the claim fails with `invalid_grant` (`key name now in use`) and the approval stays open for a minute so they can retry after renaming.

## Authorization-code flow with PKCE (web apps)

For apps that can receive a browser redirect. Public clients only: no `client_secret` exists yet, so PKCE is mandatory.

1. Send the user to:

   ```
   GET /oauth/authorize?response_type=code
       &client_id=my-app&name=my-app-key&author=alice&ttl=2592000
       &redirect_uri=https://portal.example.org/cb
       &state=<random>&code_challenge=<S256>&code_challenge_method=S256
   ```

   `author`, `ttl` and `project` are optional, as in the device flow. `redirect_uri` must be absolute `https` (or `http` to `localhost`, `127.0.0.1` or `[::1]` for development) with no fragment or credentials. Any port must be a valid number (0–65535). The host must be an IP address or a plain ASCII host name of letters, digits and hyphens (send an internationalized domain name in its punycode `xn--` form). Backslashes, spaces, tabs, newlines and other control characters are refused anywhere in the URI. Validation failures (including a `ttl` the server does not allow) render an error page and **never** redirect, since the destination is unverified at that point.

2. The user signs in (you get bounced through login and back), sees the consent page — destination origin shown prominently, models with per-model consent, replace checkbox when relevant — and approves or denies.

   - Approve → `302` to `redirect_uri?code=<auth_code>&state=<state>`
   - Deny → `302` to `redirect_uri?error=access_denied&state=<state>`
   - Redeem → POST `/oauth/token` (see step 3 below)

3. Redeem within **60 seconds**, once:

   ```
   POST /oauth/token
   grant_type=authorization_code&code=…&client_id=…&redirect_uri=…&code_verifier=…
   ```

   `redirect_uri` must match the approved value exactly and the verifier must hash (S256) to the original challenge. Success returns the same JSON shape as the device flow. Replaying a used code returns `invalid_grant` **and revokes the key that was minted**, so a leaked code can't be traded for a live key — redeem promptly and store the token safely.

### Minimal browser example

For a complete, commented example that keeps the key in `localStorage`, shows the key's usage and a models table, and splits the logic into a reusable ES module (`lumen-oauth.js`), see [`examples/auth`](https://github.com/ncsa/lumen/tree/main/examples/auth) in the repository.

Serve this from the page that hosts your callback (`redirect_uri`). Keep the server response for the callback route headers-only if you can; at minimum set `Referrer-Policy: no-referrer` so the code never leaks onward.

```html
<!doctype html>
<meta charset="utf-8">
<meta name="referrer" content="no-referrer">
<title>Get a Lumen key</title>
<button id="start">Connect Lumen</button>
<pre id="out"></pre>
<script>
const LUMEN = "https://lumen.example.edu";
const CB = location.origin + location.pathname;
const enc = v => { const b = new Uint8Array(v); let s = ""; b.forEach(c => s += String.fromCharCode(c));
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""); };

async function start() {
  const verifier = enc(crypto.getRandomValues(new Uint8Array(48)));
  const challenge = enc(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  const state = enc(crypto.getRandomValues(new Uint8Array(16)));
  sessionStorage.setItem("oauth", JSON.stringify({ verifier, state }));
  const q = new URLSearchParams({ response_type: "code", client_id: "my-web-app",
    name: "my-web-app-key", redirect_uri: CB, state, code_challenge: challenge,
    code_challenge_method: "S256" });
  location = LUMEN + "/oauth/authorize?" + q;
}

async function callback() {
  const saved = JSON.parse(sessionStorage.getItem("oauth") || "null");
  sessionStorage.removeItem("oauth");
  const p = new URLSearchParams(location.search);
  history.replaceState(null, "", location.pathname);   // strip code/state from the URL
  if (!saved || p.get("state") !== saved.state) return out("state mismatch — possible CSRF");
  if (p.get("error")) return out("denied: " + p.get("error"));
  const r = await fetch(LUMEN + "/oauth/token", { method: "POST", body: new URLSearchParams({
    grant_type: "authorization_code", code: p.get("code"), client_id: "my-web-app",
    redirect_uri: CB, code_verifier: saved.verifier }) });
  const j = await r.json();
  out(r.ok ? "key: " + j.access_token : "error: " + j.error);
}

const out = m => document.getElementById("out").textContent = m;
location.search ? callback() : document.getElementById("start").onclick = start;
</script>
```

The example is deliberately naive about key custody: a page whose only job is to obtain a key should **show it once for copying and keep nothing**. If your app holds the key in browser state, remember any script running on your origin can read it too.


## Project keys

Add `project` to either request to ask for a key for a [project](../projects/projects.md) instead of a personal key. It takes the project's UUID or its exact name; a value that looks like a UUID is matched against project UUIDs only. Project names are not guaranteed to be unique: if a name matches more than one project the request is refused, so prefer the UUID. It is used exactly as sent. A blank value, a value longer than 256 characters, or one containing a NUL character fails with `invalid_request` (an error page in the authorization-code flow).

The project is looked up only once the user has signed in, so the device-flow request itself never reveals whether a project exists.

- **Membership:** the approving user must be a member of the project (owner, manager or user), and the project must be active. Administrators get no exception: an admin who is not a member is refused like anyone else.
- **One key for the user role:** a member with the `user` role can hold one key in the project. If they already have one, the request is refused unless it uses the name of that key; with the same name the consent page offers to replace it, as for personal keys. Owners and managers have no limit.
- **Ownership:** the key belongs to the project and records the approver as its creator. The replace checkbox only ever matches a key the approver created in that project, never a teammate's key with the same name.
- **Models:** the consent page shows **Key for project …** and lists the project's models as **approved** (no acknowledgment needed, or acknowledged for the project) or **not approved: a project manager must acknowledge it**. The key can use only approved models. Owners and managers can acknowledge a model from the consent page; approving the request does not wait for it.

When the rule refuses a request, the browser shows an error page with HTTP **403**, and no key is minted. The rule is checked when the consent page opens, again on approval, and once more when your app collects the key, so a member removed in between is refused too.

A deactivated account that opens `/device` or the consent page at `/oauth/authorize` is sent to the login page and cannot approve or deny. If the approving account is deactivated after approving, no key is minted, personal or project.

When Lumen refuses a request for one of these reasons, no key is minted, and in the device flow the next poll of `/oauth/token` returns `400 {"error": "access_denied", "error_description": "…"}` with the reason:

- `the approving account is deactivated`
- `the approving account is not a member of project '<project>', or the project does not exist or is inactive` (with `; use the project UUID` when the name matched more than one project)
- `members with the user role can hold one key in project '<project>'; request it with the name of your existing key to replace it`

If the name points at a different project when the user approves than when the page opened, the page is shown again with the new project and must be approved again. If the project is deleted after approval, the request goes with it, and `/oauth/token` answers `invalid_grant`.

The reason repeats only the `project` value you sent. A plain **Deny** keeps the description `the user denied the request`. In the authorization-code flow, a refusal when the page opens or on approval is shown on the 403 page (there is no redirect), and a refusal at redemption returns the same `access_denied` error from `/oauth/token`.

## Key expiry

A Lumen administrator can make keys expire with `api.keys.max_ttl`, the longest lifetime a key may have, and `api.keys.default_ttl`, the lifetime a key gets when none is asked for (lowered to `max_ttl` when larger). Keys from these flows are always normal keys. By default there is no maximum and no default, so keys never expire unless one is asked for.

- Send `ttl` (seconds) to ask for a different lifetime. A value that is not a whole number, is above the maximum, or is `0` (never) while the server has a maximum is rejected with `invalid_request`. Leave it out to get the server's default: `default_ttl` lowered to `max_ttl`, or `max_ttl` when no default is set.
- The approver sees an **Expires after** choice on the consent page, pre-selected with your `ttl` (or the server's default) and may change it; the server checks the choice again.
- The key's lifetime counts from the moment it is minted, at `/oauth/token`. The token response's `expires_at` gives the expiry in UTC (ISO 8601, e.g. `2026-11-16T12:00:00Z`), or `null` when the key never expires.
- An expired key is revoked: `/v1` answers `401`, and your tool should run the key request again. Users can also change an existing key's expiry on their [Profile](./profile.md).

## Consent-page behavior

![Lumen's consent page for a device-flow request](../img/oauth-consent.png)

- Users must be signed in; you never see or handle credentials.
- Every unverified `client_id` is shown under an **Unverified application** warning banner.
- The model list is a table with an **Acknowledgment** column, matching the Models page: **required** pills with an **Acknowledge** button for models needing consent (the same dialog as the profile page, recorded immediately when confirmed, independent of the approve button), **acknowledged** pills with the acceptance date, and **early access** pills.
- An **Expires after** dropdown sets how long the key stays valid, counted from when the application collects it. It offers choices up to the server's maximum, pre-selects the requested `ttl` (or the server's default), and the server checks the choice again on approval.
- Approving does not change any existing keys unless the user ticked **Replace the secret of key …** for a same-name key; the page then shows the key's current hint so users recognize what they're replacing. That key keeps its name and usage stats and only gets a new secret, once the application collects it.
- Keys created through these flows record their `client_id` (and `author`) as provenance, visible on the user's [Profile](./profile.md) key list tooltip, so users can see which tool asked for each key and revoke it there. A revoked key is deactivated and its usage kept; it stays listed under **Show revoked keys**, with the revocation time and, when known, who revoked it in the badge tooltip. A key revoked automatically because its authorization code was replayed shows no name. Times for keys revoked before this was recorded are approximate.
