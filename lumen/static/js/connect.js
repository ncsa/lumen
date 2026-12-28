// Builds OpenCode / Copilot CLI / curl / Python connection snippets for the /connect page.
// Reads server data from #connect-data; the OpenCode and Copilot CLI configs cover every
// accessible model (leaving out embedding and decision models), while the curl/Python
// examples follow the model selector and
// adapt to the selected model's modalities (image / audio).
(function () {
  const dataEl = document.getElementById("connect-data");
  if (!dataEl) return;
  const data = JSON.parse(dataEl.textContent);
  const BASE = data.base_url;
  const PLACEHOLDER = "MODEL";

  const select = document.getElementById("connect-model");

  function modelById(id) {
    return data.models.find((m) => m.id === id) || null;
  }

  // ── snippet block factory ────────────────────────────────────────────────
  function block(title, code, extraButtons, note) {
    const wrap = document.createElement("div");
    wrap.className = "snippet mb-3";

    const head = document.createElement("div");
    head.className = "d-flex justify-content-between align-items-center mb-1 gap-2";
    const label = document.createElement("span");
    label.className = "fw-semibold";
    label.textContent = title;
    head.appendChild(label);

    const btns = document.createElement("div");
    btns.className = "d-flex gap-2";
    (extraButtons || []).forEach((b) => btns.appendChild(b));

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-sm btn-outline-secondary";
    copyBtn.textContent = "Copy";
    copyBtn.setAttribute("aria-label", "Copy " + title + " to clipboard");
    copyBtn.addEventListener("click", () => {
      navigator.clipboard.writeText(code).then(() => {
        copyBtn.textContent = "Copied!";
        setTimeout(() => { copyBtn.textContent = "Copy"; }, 2000);
      });
    });
    btns.appendChild(copyBtn);
    head.appendChild(btns);

    const pre = document.createElement("pre");
    pre.className = "border rounded p-2 bg-light mb-0";
    pre.style.overflow = "auto";
    const codeEl = document.createElement("code");
    codeEl.textContent = code;
    pre.appendChild(codeEl);

    wrap.appendChild(head);
    wrap.appendChild(pre);
    if (note) {
      const n = document.createElement("p");
      n.className = "text-muted small mt-1 mb-0";
      n.textContent = note;
      wrap.appendChild(n);
    }
    return wrap;
  }

  // ── JSONC output ─────────────────────────────────────────────────────────
  // OpenCode reads JSONC, so the generated config can explain itself in
  // comments. JSON.stringify cannot write one, so a member whose value is
  // { comment: "text" } is emitted as // lines (one per \n in the text) with
  // its key dropped.
  function isComment(value) {
    return value !== null && typeof value === "object" && typeof value.comment === "string";
  }

  function toJsonc(value, depth) {
    depth = depth || 0;
    const indent = "  ".repeat(depth);
    const inner = indent + "  ";
    if (isComment(value)) {
      return value.comment.split("\n").map((line) => indent + "// " + line).join("\n");
    }
    if (Array.isArray(value)) {
      if (!value.length) return "[]";
      const items = value.map((item) => inner + toJsonc(item, depth + 1));
      return "[\n" + items.join(",\n") + "\n" + indent + "]";
    }
    if (value !== null && typeof value === "object") {
      const members = Object.keys(value)
        .filter((key) => value[key] !== undefined)
        .map((key) => ({ key: key, value: value[key] }));
      if (!members.length) return "{}";
      const lines = members.map((member, i) => {
        const text = isComment(member.value)
          ? toJsonc(member.value, depth + 1)
          : inner + JSON.stringify(member.key) + ": " + toJsonc(member.value, depth + 1);
        // A // line takes no separator; a member keeps its comma while a
        // member still follows it.
        const later = members.slice(i + 1).some((next) => !isComment(next.value));
        return text + (!isComment(member.value) && later ? "," : "");
      });
      return "{\n" + lines.join("\n") + "\n" + indent + "}";
    }
    return JSON.stringify(value);
  }

  // Why the cache-read rate repeats the input price: Lumen bills it that way,
  // and OpenCode would otherwise bill the tokens as free.
  function cacheNote() {
    return "No cache-read rate is configured, so it repeats the input price:\n" +
      "Lumen bills an unset cache-read price at the input price; OpenCode\n" +
      "charges nothing for a cache price the config does not state.";
  }

  // ── OpenCode (every accessible chat model) ────────────────────────────────
  function openCodeConfig() {
    const models = {};
    // OpenCode chats, so embedding and decision models (callable only through
    // /v1/embeddings, /v1/systemone and /v1/decisions) are left out.
    const chatModels = data.models.filter((m) => !m.embedding && !m.decision);
    if (chatModels.length) {
      chatModels.forEach((m) => {
        const entry = { name: m.name + " via " + data.provider_name };
        if (m.context_window) {
          entry.limit = {
            context: m.context_window,
            output: m.max_output_tokens || m.context_window,
          };
        }
        // Costs are USD per million tokens — OpenCode's models.dev cost unit.
        // OpenCode prices cached input and cache writes separately
        // (cost.cache.read / cost.cache.write) and charges nothing for a side
        // the file does not state. Lumen bills an unset read rate at the input
        // price and an unset write rate at 0, so both sides are written to
        // agree: an unset read is filled with the input price (with a comment
        // saying so) and an unset write is written as 0.
        entry.cost = {
          input: m.input_cost_per_million,
          output: m.output_cost_per_million,
        };
        const inputRate = m.input_cost_per_million;
        const readRate = m.cached_input_cost_per_million != null
          ? m.cached_input_cost_per_million : inputRate;
        const writeRate = m.cache_write_cost_per_million != null
          ? m.cache_write_cost_per_million : 0;
        const cache = {};
        if (m.cached_input_cost_per_million == null && readRate != null) {
          cache["//"] = { comment: cacheNote() };
        }
        if (readRate != null) cache.read = readRate;
        cache.write = writeRate;
        entry.cost.cache = cache;
        // Capability fields (issue #79). OpenCode derives image support from
        // modalities.input — attachment alone does not gate image requests —
        // and reads tool_call (underscored) for function calling. Unknown
        // fields stay omitted, except tool_call: OpenCode assumes tool
        // calling unless the config says false, so it is always written.
        if ((m.input_modalities && m.input_modalities.length) ||
            (m.output_modalities && m.output_modalities.length)) {
          entry.modalities = {};
          if (m.input_modalities && m.input_modalities.length) entry.modalities.input = m.input_modalities;
          if (m.output_modalities && m.output_modalities.length) entry.modalities.output = m.output_modalities;
        }
        if (m.input_modalities && m.input_modalities.includes("image")) entry.attachment = true;
        entry.tool_call = m.supports_function_calling === true;
        if (m.supports_reasoning === true) entry.reasoning = true;
        models[m.id] = entry;
      });
    } else {
      models[PLACEHOLDER] = { name: "Model via " + data.provider_name };
    }
    return {
      "$schema": "https://opencode.ai/config.json",
      provider: {
        [data.provider]: {
          npm: "@ai-sdk/openai-compatible",
          name: data.provider_name,
          options: { baseURL: BASE, apiKey: "{env:LUMEN_API_KEY}" },
          models: models,
        },
      },
    };
  }

  function renderOpenCode() {
    const container = document.getElementById("examples-opencode");
    container.innerHTML = "";
    const json = toJsonc(openCodeConfig());

    const download = document.createElement("button");
    download.type = "button";
    download.className = "btn btn-sm btn-primary";
    download.textContent = "Download config.jsonc";
    download.setAttribute("aria-label", "Download opencode.jsonc");
    download.addEventListener("click", () => {
      const blob = new Blob([json], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "opencode.jsonc";
      a.click();
      URL.revokeObjectURL(url);
    });

    container.appendChild(block("opencode.jsonc", json, [download],
      "Comments are JSONC — OpenCode reads opencode.jsonc as well as opencode.json."));
  }

  // ── GitHub Copilot CLI (~/.copilot/providers.json) ───────────────────────
  // One "lumen" provider plus one model entry per canonical model, in the shape
  // lumen.sh --copilot writes. The page has no aliases (connect-data lists
  // canonical models only); the script adds them.
  const COPILOT_PROVIDER = "lumen";
  const COPILOT_EFFORTS = ["low", "medium", "high"];

  function copilotModel(m) {
    const entry = {
      id: m.id,
      provider: COPILOT_PROVIDER,
      name: m.id + " via Lumen",
    };
    const context = m.context_window;
    const output = m.max_output_tokens;
    if (context && output) {
      entry.maxPromptTokens = context - output;
      entry.maxContextWindowTokens = context;
      entry.maxOutputTokens = output;
    } else if (context) {
      // Without a known output cap the whole window is available to the prompt.
      entry.maxPromptTokens = context;
      entry.maxContextWindowTokens = context;
    } else if (output) {
      entry.maxOutputTokens = output;
    }
    const supports = {
      vision: !!(m.input_modalities && m.input_modalities.includes("image")),
      toolCalls: m.supports_function_calling === true,
    };
    // Lumen stores no per-model effort levels yet, so every reasoning model
    // gets Copilot's default three.
    if (m.supports_reasoning === true) {
      supports.thinking = true;
      supports.reasoning_effort = COPILOT_EFFORTS.slice();
    }
    entry.capabilities = { supports: supports };
    return entry;
  }

  function copilotConfig() {
    // Skip models without text input (audio-only speech models), embedding
    // models and decision models, as lumen.sh does; unknown modalities are kept.
    const usable = data.models.filter((m) => !m.embedding && !m.decision &&
      (!(m.input_modalities && m.input_modalities.length) || m.input_modalities.includes("text")));
    const models = usable.length
      ? usable.map(copilotModel)
      : [{ id: PLACEHOLDER, provider: COPILOT_PROVIDER, name: PLACEHOLDER + " via Lumen" }];
    return {
      providers: [{
        name: COPILOT_PROVIDER,
        type: "openai",
        baseUrl: BASE,
        wireApi: "completions",
        apiKey: "YOUR_LUMEN_API_KEY",
      }],
      models: models,
    };
  }

  function renderCopilot() {
    const container = document.getElementById("examples-copilot");
    if (!container) return;
    container.innerHTML = "";
    const json = JSON.stringify(copilotConfig(), null, 2);

    const download = document.createElement("button");
    download.type = "button";
    download.className = "btn btn-sm btn-primary";
    download.textContent = "Download providers.json";
    download.setAttribute("aria-label", "Download providers.json");
    download.addEventListener("click", () => {
      const blob = new Blob([json], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "providers.json";
      a.click();
      URL.revokeObjectURL(url);
    });

    container.appendChild(block("providers.json", json, [download],
      "Replace YOUR_LUMEN_API_KEY with your API key."));
  }

  // ── curl ─────────────────────────────────────────────────────────────────
  function curlText(id) {
    return "curl " + BASE + "/chat/completions \\\n" +
      '  -H "Authorization: Bearer $LUMEN_API_KEY" \\\n' +
      '  -H "Content-Type: application/json" \\\n' +
      "  -d '{\n" +
      '    "model": "' + id + '",\n' +
      '    "messages": [{"role": "user", "content": "Hello!"}]\n' +
      "  }'";
  }
  function curlVision(id) {
    return "curl " + BASE + "/chat/completions \\\n" +
      '  -H "Authorization: Bearer $LUMEN_API_KEY" \\\n' +
      '  -H "Content-Type: application/json" \\\n' +
      "  -d '{\n" +
      '    "model": "' + id + '",\n' +
      '    "messages": [{"role": "user", "content": [\n' +
      '      {"type": "text", "text": "What is in this image?"},\n' +
      '      {"type": "image_url", "image_url": {"url": "https://example.com/photo.jpg"}}\n' +
      "    ]}]\n  }'";
  }
  function curlAudioChat(id) {
    // Base64 audio is too large for an inline -d argument, so build the request
    // body in a file (embedding the audio) and post it with -d @file.
    return "# 1) Build the request body, embedding the base64-encoded audio\n" +
      "cat > chat.json << EOF\n" +
      "{\n" +
      '  "model": "' + id + '",\n' +
      '  "messages": [{"role": "user", "content": [\n' +
      '    {"type": "text", "text": "<|audio|> can you transcribe the speech into a written format?"},\n' +
      "    {\"type\": \"input_audio\", \"input_audio\": {\"data\": \"$(base64 < audio.mp3 | tr -d '\\n')\", \"format\": \"mp3\"}}\n" +
      "  ]}]\n" +
      "}\n" +
      "EOF\n\n" +
      "# 2) Send it\n" +
      "curl " + BASE + "/chat/completions \\\n" +
      '  -H "Authorization: Bearer $LUMEN_API_KEY" \\\n' +
      '  -H "Content-Type: application/json" \\\n' +
      "  -d @chat.json";
  }
  function curlTranscribe(id) {
    return "curl " + BASE + "/audio/transcriptions \\\n" +
      '  -H "Authorization: Bearer $LUMEN_API_KEY" \\\n' +
      "  -F file=@audio.mp3 \\\n" +
      "  -F model=" + id;
  }
  function curlDecision(id) {
    return "curl " + BASE + "/systemone \\\n" +
      '  -H "Authorization: Bearer $LUMEN_API_KEY" \\\n' +
      '  -H "Content-Type: application/json" \\\n' +
      "  -d '{\n" +
      '    "model": "' + id + '",\n' +
      '    "state": "My order arrived broken and I want a refund today.",\n' +
      '    "questions": {\n' +
      '      "refund": {"type": "noul", "instructions": "Is the customer asking for a refund?"},\n' +
      '      "team": {"type": "choice", "instructions": "Which team should handle this?",\n' +
      '               "criteria": {"billing": "Payments and refunds", "shipping": "Delivery problems"}}\n' +
      "    }\n  }'";
  }

  // ── Python ─────────────────────────────────────────────────────────────────
  const PY_SETUP =
    "import os\n" +
    "from openai import OpenAI\n\n" +
    "client = OpenAI(\n" +
    '    base_url="' + BASE + '",\n' +
    '    api_key=os.environ["LUMEN_API_KEY"],\n' +
    ")\n";
  function pyText(id) {
    return PY_SETUP + "\n" +
      "resp = client.chat.completions.create(\n" +
      '    model="' + id + '",\n' +
      '    messages=[{"role": "user", "content": "Hello!"}],\n' +
      ")\n" +
      "print(resp.choices[0].message.content)";
  }
  function pyVision(id) {
    return PY_SETUP + "\n" +
      "resp = client.chat.completions.create(\n" +
      '    model="' + id + '",\n' +
      '    messages=[{"role": "user", "content": [\n' +
      '        {"type": "text", "text": "What is in this image?"},\n' +
      '        {"type": "image_url", "image_url": {"url": "https://example.com/photo.jpg"}},\n' +
      "    ]}],\n)\n" +
      "print(resp.choices[0].message.content)";
  }
  function pyAudioChat(id) {
    return "import base64\n" + PY_SETUP + "\n" +
      'with open("audio.mp3", "rb") as f:\n' +
      "    audio_b64 = base64.b64encode(f.read()).decode()\n\n" +
      "resp = client.chat.completions.create(\n" +
      '    model="' + id + '",\n' +
      '    messages=[{"role": "user", "content": [\n' +
      '        {"type": "text", "text": "<|audio|> can you transcribe the speech into a written format?"},\n' +
      '        {"type": "input_audio", "input_audio": {"data": audio_b64, "format": "mp3"}},\n' +
      "    ]}],\n)\n" +
      "print(resp.choices[0].message.content)";
  }
  function pyTranscribe(id) {
    return PY_SETUP + "\n" +
      'with open("audio.mp3", "rb") as f:\n' +
      "    result = client.audio.transcriptions.create(\n" +
      '        model="' + id + '", file=f,\n' +
      "    )\n" +
      "print(result.text)";
  }
  // /v1/systemone is not an OpenAI API, so this example uses plain HTTP.
  function pyDecision(id) {
    return "import os\nimport requests\n\n" +
      "resp = requests.post(\n" +
      '    "' + BASE + '/systemone",\n' +
      '    headers={"Authorization": "Bearer " + os.environ["LUMEN_API_KEY"]},\n' +
      "    json={\n" +
      '        "model": "' + id + '",\n' +
      '        "state": "My order arrived broken and I want a refund today.",\n' +
      '        "questions": {\n' +
      '            "refund": {"type": "noul", "instructions": "Is the customer asking for a refund?"},\n' +
      '            "team": {"type": "choice", "instructions": "Which team should handle this?",\n' +
      '                     "criteria": {"billing": "Payments and refunds", "shipping": "Delivery problems"}},\n' +
      "        },\n" +
      "    },\n" +
      "    timeout=60,\n" +
      ")\n" +
      "resp.raise_for_status()\n" +
      'print(resp.json()["answers"])';
  }

  // ── R (ellmer) ───────────────────────────────────────────────────────────
  function rSetup(id) {
    return "library(ellmer)\n\n" +
      "chat <- chat_openai_compatible(\n" +
      '  base_url = "' + BASE + '",\n' +
      '  name = "' + data.provider_name + '",\n' +
      '  model = "' + id + '",\n' +
      '  credentials = function() Sys.getenv("LUMEN_API_KEY")\n' +
      ")\n";
  }
  function rText(id) {
    return rSetup(id) + "\n" + 'chat$chat("Hello!")';
  }
  function rVision(id) {
    return rSetup(id) + "\n" +
      "chat$chat(\n" +
      '  "What is in this image?",\n' +
      '  content_image_url("https://example.com/photo.jpg")\n' +
      ")";
  }

  function render() {
    renderOpenCode();
    renderCopilot();

    const sel = select ? select.value : "";
    const model = sel ? modelById(sel) : null;
    const id = model ? model.id : PLACEHOLDER;
    const input = (model && model.input_modalities) || [];
    const generic = !model;
    const hasText = input.indexOf("text") !== -1;
    const hasImage = input.indexOf("image") !== -1;
    const hasAudio = input.indexOf("audio") !== -1;
    // Audio-only models are speech models (e.g. granite-speech); they have no
    // text input so the plain text-chat example is not meaningful for them, but
    // they work through both the transcription endpoint and chat/completions.
    const audioOnly = hasAudio && !hasText;
    const AUDIO_NOTE = "Some audio models require an audio placeholder token in the text — granite-speech uses " +
      "<|audio|>. Check the model's card for the exact token.";

    const curl = document.getElementById("examples-curl");
    const py = document.getElementById("examples-python");
    const r = document.getElementById("examples-r");
    curl.innerHTML = "";
    py.innerHTML = "";
    r.innerHTML = "";

    // A decision model answers only /v1/systemone and /v1/decisions, which ellmer does not cover.
    if (model && model.decision) {
      curl.appendChild(block("Decision", curlDecision(id)));
      py.appendChild(block("Decision", pyDecision(id)));
      const note = document.createElement("p");
      note.className = "text-muted small mb-0";
      note.textContent = "Decision models aren't covered by the R examples. Use the curl or Python tab.";
      r.appendChild(note);
      return;
    }

    if (generic || hasText) {
      curl.appendChild(block("Chat completion", curlText(id)));
      py.appendChild(block("Chat completion", pyText(id)));
      r.appendChild(block("Chat completion", rText(id)));
    }
    if (hasImage) {
      curl.appendChild(block("Vision (image input)", curlVision(id)));
      py.appendChild(block("Vision (image input)", pyVision(id)));
      r.appendChild(block("Vision (image input)", rVision(id)));
    }
    if (hasAudio) {
      curl.appendChild(block("Audio in chat", curlAudioChat(id), null, AUDIO_NOTE));
      py.appendChild(block("Audio in chat", pyAudioChat(id), null, AUDIO_NOTE));
    }
    // The transcription endpoint is for speech-to-text (audio-only) models.
    if (audioOnly) {
      curl.appendChild(block("Audio transcription", curlTranscribe(id)));
      py.appendChild(block("Audio transcription", pyTranscribe(id)));
    }
    // ellmer covers text and vision models; audio-only speech models have no R
    // example, so leave a pointer rather than an empty pane.
    if (!r.children.length) {
      const note = document.createElement("p");
      note.className = "text-muted small mb-0";
      note.textContent = "This model's audio features aren't covered by the R examples. " +
        "Use the curl or Python tab for audio models.";
      r.appendChild(note);
    }
  }

  if (select) select.addEventListener("change", render);
  render();
})();
