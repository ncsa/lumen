#!/usr/bin/env Rscript
# Minimal Lumen client in R with httr2 and jsonlite.
#
# Usage:
#   Rscript lumen_client.R models
#   Rscript lumen_client.R usage
#   Rscript lumen_client.R chat "your prompt" [--model M] [--stream]
#
# Configuration: environment variables win over the [lumen] section of
# $LUMEN_CONFIG_DIR/config.ini (default ~/.config/lumen/config.ini), which
# ./lumen.sh writes at login (base_url, api_key); chat_model is added by hand:
#   LUMEN_BASE_URL   (base_url)    required, e.g. http://localhost:5001
#   LUMEN_API_KEY    (api_key)     required
#   LUMEN_CHAT_MODEL (chat_model)  default qwen3.8-27b

USAGE <- paste(
  "Usage:",
  "  Rscript lumen_client.R models",
  "  Rscript lumen_client.R usage",
  '  Rscript lumen_client.R chat "your prompt" [--model M] [--stream]',
  sep = "\n"
)

die <- function(...) {
  message("Error: ", ...)
  quit(save = "no", status = 1)
}

usage <- function(status = 1) {
  cat(USAGE, "\n", sep = "", file = if (status == 0) stdout() else stderr())
  quit(save = "no", status = status)
}

`%||%` <- function(x, y) if (is.null(x) || length(x) == 0) y else x

# Read the [lumen] section of config.ini into a named list (empty if absent).
read_ini <- function(path) {
  if (!file.exists(path)) return(list())
  values <- list()
  in_lumen <- FALSE
  for (line in readLines(path, warn = FALSE, encoding = "UTF-8")) {
    if (grepl("^\\s*\\[", line)) {
      in_lumen <- grepl("^\\s*\\[lumen\\]\\s*$", line)
    } else if (in_lumen && !grepl("^\\s*[#;]", line) && grepl("[=:]", line)) {
      key <- trimws(sub("[=:].*$", "", line))
      if (nzchar(key) && is.null(values[[key]])) values[[key]] <- trimws(sub("^[^=:]*[=:]", "", line))
    }
  }
  values
}

config_dir <- Sys.getenv("LUMEN_CONFIG_DIR")
if (!nzchar(config_dir)) config_dir <- file.path(path.expand("~"), ".config", "lumen")
config_file <- file.path(config_dir, "config.ini")
ini <- read_ini(config_file)

# Environment variable first, then [lumen] <key> in config.ini.
setting <- function(env_name, key, default = "") {
  value <- Sys.getenv(env_name)
  if (nzchar(value)) value else ini[[key]] %||% default
}

base_url <- sub("/+$", "", setting("LUMEN_BASE_URL", "base_url"))
api_key <- setting("LUMEN_API_KEY", "api_key")
chat_model <- setting("LUMEN_CHAT_MODEL", "chat_model", "qwen3.8-27b")

# Command line: models | usage | chat "<prompt>" [--model M] [--stream]
args <- commandArgs(trailingOnly = TRUE)
if (length(args) == 0) usage()
if (args[1] %in% c("-h", "--help")) usage(0)
command <- args[1]
rest <- args[-1]
prompt <- NULL
model <- chat_model
stream <- FALSE
if (command %in% c("models", "usage")) {
  if (length(rest) > 0) usage()
} else if (command == "chat") {
  i <- 1
  while (i <= length(rest)) {
    arg <- rest[i]
    if (arg == "--model" && i < length(rest)) {
      model <- rest[i + 1]
      i <- i + 1
    } else if (arg == "--stream") {
      stream <- TRUE
    } else if (arg %in% c("-h", "--help")) {
      usage(0)
    } else if (is.null(prompt) && !startsWith(arg, "--")) {
      prompt <- arg
    } else {
      usage()
    }
    i <- i + 1
  }
  if (is.null(prompt)) usage()
} else {
  usage()
}

for (pkg in c("httr2", "jsonlite")) {
  if (!requireNamespace(pkg, quietly = TRUE)) {
    die("the ", pkg, ' package is required: install.packages(c("httr2", "jsonlite"))')
  }
}
if (utils::packageVersion("httr2") < "1.1.0") {
  die('httr2 1.1.0 or newer is required: install.packages("httr2")')
}
if (!nzchar(base_url) || !nzchar(api_key)) {
  die("LUMEN_BASE_URL and LUMEN_API_KEY must be set (in the environment or in ",
      config_file, "). Run ./lumen.sh to log in.")
}

# A request to {base_url}/v1{path} with the API key as a Bearer token.
lumen_request <- function(path) {
  httr2::request(paste0(base_url, "/v1", path)) |>
    httr2::req_auth_bearer_token(api_key)
}

# Run expr; turn an HTTP error status or a connection failure into a short message.
with_errors <- function(path, expr) {
  tryCatch(expr,
    httr2_http = function(e) {
      body <- tryCatch(httr2::resp_body_string(e$resp), error = function(err) "")
      die("HTTP ", httr2::resp_status(e$resp), " from ", path, ": ", substr(body, 1, 500))
    },
    httr2_failure = function(e) die("cannot reach ", base_url, ": ", conditionMessage(e))
  )
}

get_json <- function(path) {
  with_errors(path, lumen_request(path) |> httr2::req_perform() |> httr2::resp_body_json())
}

chat <- function(prompt, model, stream) {
  req <- lumen_request("/chat/completions") |>
    httr2::req_body_json(list(
      model = model,
      messages = list(list(role = "user", content = prompt)),
      stream = stream
    ))
  if (!stream) {
    body <- with_errors("/chat/completions", req |> httr2::req_perform() |> httr2::resp_body_json())
    cat(body$choices[[1]]$message$content, "\n", sep = "")
    return(invisible())
  }
  # Server-sent events: one "data: {json}" event per chunk, then "data: [DONE]".
  resp <- with_errors("/chat/completions", httr2::req_perform_connection(req))
  on.exit(close(resp))
  repeat {
    event <- httr2::resp_stream_sse(resp)
    if (is.null(event) || identical(event$data, "[DONE]")) break
    chunk <- jsonlite::fromJSON(event$data, simplifyVector = FALSE)
    # A failure after the 200 (upstream or billing) arrives as an event with a
    # top-level "error" object, followed by [DONE].
    if (!is.null(chunk$error)) {
      cat("\n")
      die(if (is.list(chunk$error)) chunk$error$message %||% "unknown error" else chunk$error)
    }
    for (choice in chunk$choices) cat(choice$delta$content %||% "")
    flush(stdout())
  }
  cat("\n")
}

if (command == "models") {
  for (m in get_json("/models")$data) cat(m$id, "\n", sep = "")
} else if (command == "usage") {
  cat(jsonlite::toJSON(get_json("/usage"), auto_unbox = TRUE, pretty = TRUE,
                       null = "null", digits = NA), "\n", sep = "")
} else {
  chat(prompt, model, stream)
}
