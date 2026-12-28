#!/usr/bin/env Rscript
# Chat with Lumen from R with ellmer; the answer is printed as it streams in.
#
#   export LUMEN_BASE_URL=https://lumen.example.edu
#   export LUMEN_API_KEY=sk_...
#   export LUMEN_CHAT_MODEL=your-chat-model   # optional, default qwen3.8-27b
#   Rscript lumen_client.R "Say hello"
library(ellmer)

die <- function(...) {
  message("Error: ", ...)
  quit(save = "no", status = 1)
}

if (utils::packageVersion("ellmer") < "0.4.0") {
  die('ellmer 0.4.0 or newer is required: install.packages("ellmer")')
}
base_url <- sub("/+$", "", Sys.getenv("LUMEN_BASE_URL"))
if (!nzchar(base_url) || !nzchar(Sys.getenv("LUMEN_API_KEY"))) {
  die("LUMEN_BASE_URL and LUMEN_API_KEY must be set. Run ./lumen.sh to log in.")
}
model <- Sys.getenv("LUMEN_CHAT_MODEL")
if (!nzchar(model)) model <- "qwen3.8-27b"
args <- commandArgs(trailingOnly = TRUE)
prompt <- if (length(args) > 0) args[1] else "Say hello in three words"

chat <- chat_openai_compatible(
  base_url = paste0(base_url, "/v1"),
  name = "Lumen",
  # A function, so the key is read when needed and never stored in `chat`.
  credentials = function() Sys.getenv("LUMEN_API_KEY"),
  model = model,
  echo = "output"
)
tryCatch(chat$chat(prompt), error = function(e) die(conditionMessage(e)))

# A failure after the answer started (upstream or billing) arrives as a stream
# event with an "error" object. ellmer skips it, but keeps it in the response.
error <- chat$last_turn()@json$error
if (!is.null(error)) {
  cat("\n")
  die(if (is.list(error) && !is.null(error$message)) error$message else format(error))
}
