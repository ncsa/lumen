# Model Detail

The model detail page (`/models/<name>`) shows everything you need to know about a specific model before you use it.

The page is available only when the model is public or you own it. Models awaiting acknowledgment remain visible so you can acknowledge them. Blocked, disabled, expired, deleted, and unknown models return **Not Found** without exposing metadata.

![Model detail page](../img/model-detail.png)

## Page Layout

The page is split into two columns.

### Left Column

- **Model name** with a link to the model's HuggingFace page (when available). Early-access models show an **early access** badge next to the name. When a model is reachable under alternative names (see [Model aliases](../admin/config-models.md#aliases)), those names appear as badges under the heading — they all refer to the same canonical model and share its usage history.
- **Notice** — An operator-set notice about the model, shown whenever one is set.
- **Description** — A short summary of the model.
- **README** — The model's full documentation, rendered from its HuggingFace repository.

### Right Column

#### Access Status

When the model needs acknowledgment, its acknowledgment message appears in this column, under the **Use this model** button, as a **Notice** box. It is shown here only while the model needs acknowledgment; the model's own notice always stays in the left column.

This card appears when the model requires acknowledgment before use:

| State | What You See |
|-------|-------------|
| **Not yet acknowledged** | A warning card with an "Acknowledge & Enable Access" button |
| **Already acknowledged** | A confirmation with the date you accepted |

Click the button to give one-time consent. The dialog lists everything that applies: the model's notice (when it requires acknowledgment) and an early-access warning (when the model is an early-access preview that may change or be removed). One click acknowledges all of it. After acknowledging, the model is immediately available in the chat interface and API. If the model later gains a new requirement — for example it becomes early access — you are asked to acknowledge once more.

Consent is shared with the API: an account that acknowledges a model here has satisfied it for its API keys too. API-key consumers can also acknowledge without using the web UI via `POST /v1/models/<id>/acknowledge` (see the [API reference](../guides/api-reference.md#acknowledge-a-model)).

Consent tracks the requirement type rather than the wording. Changing an
acknowledgement or early-access message alone does not ask users who already
accepted that requirement to acknowledge it again.

#### Access (Admin Only)

![Access card showing the model's owner](../img/model-access.png)

Administrators see an **Access** card showing who may use the model: either **Public** (available to everyone) or the model's **owner**. A model with no owner is available to all users and projects; an owned model is available only to its owner.

The pencil button opens the **Edit Access** dialog:

- **Owner** — a typeahead field that searches users by name or email; pick a user to make them the owner.
- **Make public** — clears the owner, making the model available to everyone.

Ownership is stored in the database and is not part of `config.yaml` — see [Configuring Models](../admin/config-models.md#access-control).

#### Availability

| Field | Description |
|-------|-------------|
| **Status** | Overall health: ok / degraded / down |
| **Endpoints** | Healthy backend count vs. total |
| **Available until** | Shown when the model has an end date; the model can no longer be used after this time |
| **Requests / hr** | Requests sent to this model in the last hour |
| **Requests / 24h** | Requests sent to this model in the last 24 hours |

#### Model Specifications

Technical details that help you decide if this model fits your task:

| Field | Description |
|-------|-------------|
| **Context Window** | How much text the model can "remember" in one conversation (roughly the input plus output combined) |
| **Max Output** | Maximum tokens the model can generate in a single reply |
| **Input** | What input types the model accepts — e.g., text, images |
| **Output** | What the model produces — typically text |
| **Knowledge Cutoff** | The date beyond which the model has no training data |
| **Reasoning** | Checkmark if the model can show its step-by-step thinking before giving an answer |
| **Function Calling** | Checkmark if the model can request to run a tool (such as a search script or data query) on the user's computer via the API — not available in Lumen's built-in chat. The user explicitly agrees to each request; the model cannot access data without their consent. |
| **First seen** | When the model was added to this Lumen instance |

#### Pricing

Shows the coin cost per million input tokens and per million output tokens, plus "Cached input" when the model sets it and "Cache write", which is always shown. Cached input is charged at its own rate when the model sets one, otherwise at the input rate; cache writes are charged at their own rate when the model sets one, otherwise they are free (0.00). An embedding or decision model produces no output tokens, so its output price shows a dash (`—`). See the [Introduction](../introduction.md#tokens-and-coins) for how coin costs are calculated.
