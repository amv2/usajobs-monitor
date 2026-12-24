# Adding AI to usajobs-monitor

AI is optional. Everything else in the tool works without it. With AI turned on you get:

- **Fit notes:** for each job, a short note comparing it with your resume. Each required qualification is marked met, unclear or missing, and you get a fit level (strong, possible, stretch or unlikely), gaps, and resume wording to fix.
- **Ranking** (`rank = true`): stronger fits are listed first in the reports and alerts. Nothing is hidden.
- **Chat with your search** (MCP): ask an AI app about your matches, eligibility and why a job was filtered out.

There are two ways to connect AI, and you can use both:

- **The tool calls the AI** on every run and writes fit notes into your reports. You pick a provider in the `[ai]` table of your profile (options 2 to 6 below).
- **Your AI app calls the tool.** You chat in an app such as Claude, and it runs the search for you (option 1). Nothing goes in `[ai]`.

## Which one should I use?

| You have | Use | Cost | Your resume goes to |
|---|---|---|---|
| A Claude subscription and the Claude desktop app | [1. Claude app](#1-claude-app-desktop-or-claude-code) for chat, and [2. Claude Code CLI](#2-claude-code-cli) for notes on every run | Included in your subscription | Anthropic, under your subscription's terms |
| A ChatGPT Plus, Pro or Business plan | [3. OpenAI Codex CLI](#3-chatgpt-through-the-openai-codex-cli) | Included in your plan | OpenAI, under your plan's terms |
| A Google account | [4. Gemini CLI](#4-gemini-cli) | Free tier, or your Google AI plan | Google, under the Gemini CLI terms |
| A fast computer and want nothing to leave it | [5. Local model with Ollama](#5-local-model-with-ollama) | Free | Nowhere: it stays on your computer |
| An API key (pay per use): Claude, OpenAI, Gemini, OpenRouter and others | [6. API key](#6-api-key-pay-per-use) | Per use, usually a few cents a run | The API provider |
| LM Studio or another local model server | [6. API key](#local-model-servers-lm-studio-ollama-vllm), no key needed | Free | Nowhere: it stays on your computer |
| Something else | [7. Any other program or model](#7-any-other-program-or-model) | Depends | Depends |

A **subscription** is the monthly plan you sign in to the app with. An **API key** is a separate, pay-per-use account for developers. Most people already have a subscription, so options 1 to 4 need no API key. A ChatGPT or Claude subscription does not include API access.

## Before you start (options 2 to 7)

1. Install the extra your resume and provider need. A PDF resume needs the `pdf` extra, with any provider. The Claude API (`provider = "anthropic"`, option 6) needs the `anthropic` extra. `ai` installs both:

   ```bash
   pipx install --force "usajobs-monitor[pdf]"   # a PDF resume, with any provider but anthropic
   pipx install --force "usajobs-monitor[ai]"    # the Claude API, plus PDF resumes
   ```

   `--force` replaces the extras you installed before, so list every one you use, for example `"usajobs-monitor[keyring,ai]"`. From a source checkout, use `pip install -e ".[ai]"` instead.

   With a `.docx`, `.md` or `.txt` resume and any provider but `anthropic`, you need no extra: Word files are read with python-docx, which the core install includes.

2. Add your resume and consent to your profile. Then pick a provider from the sections below:

   ```toml
   [ai]
   resume      = "resume.pdf"   # .pdf, .docx, .md or .txt, or a folder of versions
   send_resume = true           # required: without it your resume never leaves your computer
   fit_notes   = true           # add notes to every run
   rank        = true           # optional: stronger fits first
   provider    = "claude-cli"   # see below
   ```

3. **Allow the provider on this computer.** Options 2 to 5 and 7 run a program on your computer (option 6 doesn't, so skip this step for it). A profile can't do that by itself, so a profile someone shares with you can't start a program just because you ran it. You allow it once, outside the profile, by setting `USAJOBS_ALLOW_AI_PROVIDER` to the provider's name:

   ```bash
   export USAJOBS_ALLOW_AI_PROVIDER=claude-cli
   ```

   For scheduled runs, put that line in `~/.usajobs_env` (the file the [scheduling examples](SCHEDULING.md) load). `usajobs-monitor check-config` tells you the exact value if it's missing.

4. **Try one job first.** Use a control number from your last report:

   ```bash
   usajobs-monitor fit 812345600 --preview   # shows what would be sent; sends nothing
   usajobs-monitor fit 812345600             # sends it and prints the note
   ```

Each run rates at most `max_jobs` postings (10 by default) and remembers the notes, so later runs only rate new postings.

---

## 1. Claude app (desktop or Claude Code)

**What it is:** you chat with Claude, and Claude runs your search through the tool. Good for questions like "which of today's matches fit my resume best?" or "can I apply to 812345600 as a current federal employee?".

**What you need:** a Claude subscription, the Claude desktop app or Claude Code, and the `mcp` extra.

**Setup:**

```bash
pipx install --force "usajobs-monitor[mcp]"    # with other extras: "usajobs-monitor[keyring,ai,mcp]"
```

The extra installs the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 2.x; mcp 1.x isn't supported since 0.5. In the examples below, use the full path that `which usajobs-monitor` prints, and your profile's name.

For the Claude desktop app, add this to `claude_desktop_config.json` (Settings > Developer > Edit Config) and restart the app:

```json
{
  "mcpServers": {
    "usajobs": {
      "command": "/Users/you/.local/bin/usajobs-monitor",
      "args": ["mcp", "--profile", "me"]
    }
  }
}
```

For Claude Code:

```bash
claude mcp add usajobs -- /Users/you/.local/bin/usajobs-monitor mcp --profile me
```

Then ask, for example: "Use usajobs to search my profile, then compare the matches with my attached resume."

**What Claude can use:** `usajobs-monitor mcp` serves three read-only tools over the [Model Context Protocol](https://modelcontextprotocol.io), so an assistant can search with your filters and explain its answers:

| Tool | What it does |
|---|---|
| `search_jobs` | Searches USAJOBS (one keyword and place, or your whole profile) and returns postings sorted into matches, watch list and near misses, with the failed checks for each. |
| `screen_eligibility` | For one control number: its hiring paths, who may apply, and whether your applicant type has a route in. |
| `explain_match` | For one control number: its list, every failed check with its code, the relevance score by signal, and your decision if you recorded one. |

The server reads credentials the same way runs do (environment, then keychain), reloads your profile on every call, and accepts a `profile` argument to use another saved profile. It never changes decisions or history, and it never reads or returns your resume. Screening results are aids, not eligibility determinations.

**Good to know:**

- The tool never sends your resume here. You attach it in the chat when you want Claude to compare.
- This doesn't add notes to your scheduled reports. For that, use option 2. You can also use a scheduled task in the Claude desktop app that runs `usajobs-monitor run` and then asks Claude to review the new matches against your resume. The notes then appear in that task's chat instead of in the reports.
- The same MCP setup works in other apps that can run a local MCP server, such as the Codex CLI (`codex mcp add usajobs -- ...`) and the Gemini CLI (`gemini mcp add usajobs ...`).

## 2. Claude Code CLI

**What it is:** each run sends each new posting and your resume to Claude through the `claude` command, using your Claude subscription.

**What you need:** a Claude Pro or Max subscription and the Claude Code CLI. The desktop app alone isn't enough: you need the `claude` command in a terminal.

**Setup:**

1. Install it with `curl -fsSL https://claude.ai/install.sh | bash` (macOS and Linux) or see [Claude Code's setup page](https://code.claude.com/docs/en/setup).
2. Run `claude` once and sign in with your Claude account.
3. In your profile:

   ```toml
   [ai]
   provider = "claude-cli"
   # model  = "opus"   # optional; leave it out to use Claude Code's default
   ```

4. Allow it with `export USAJOBS_ALLOW_AI_PROVIDER=claude-cli`.

**Good to know:**

- The tool runs `claude -p --safe-mode --tools "" --strict-mcp-config --disable-slash-commands --no-session-persistence`. Claude gets no tools (no shell, no files, no web) and no MCP servers, ignores your own CLAUDE.md, memory and plugins, and saves no transcript with your resume in it. A plain `claude -p` could run commands, with no prompts at all if your Claude Code settings skip them, while reading job posting text from the internet. With these flags a posting can't make it do anything except write a note.
- Each posting uses some of your subscription's usage limits.
- **Scheduled runs:** the installer puts `claude` in `~/.local/bin`, which schedulers often don't search. Add `export PATH="$HOME/.local/bin:$PATH"` to `~/.usajobs_env`. If `claude` can't be found, the run summary says so.
- **Sign-in for scheduled runs:** the sign-in from `claude auth login` doesn't last forever, and using it doesn't extend it, so a schedule eventually writes no notes until you sign in again. For a schedule, use a one-year token instead: run `claude setup-token` (it opens your browser and prints the token), then save it with `usajobs-monitor credentials set CLAUDE_CODE_OAUTH_TOKEN`, or set that variable where the run happens. The tool hands it to `claude` for each note, and `check-config` says whether it's found. Nothing warns you before the year is up, so note the date and make a new one before then. If `ANTHROPIC_API_KEY` is set where the run happens, `claude` uses that key instead.
- **Your own command line instead:** to give the full path or extra flags, use option 7 with the same flags, for example `command = ["/Users/you/.local/bin/claude", "-p", "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"]`. `check-config` warns if a `claude` command is missing the safety flags.

## 3. ChatGPT through the OpenAI Codex CLI

**What it is:** the same as option 2, using OpenAI's `codex` command and your ChatGPT plan.

**What you need:** a ChatGPT Plus, Pro, Business, Edu or Enterprise plan (or an OpenAI API key), and the Codex CLI.

**Setup:**

1. Install it with `npm install -g @openai/codex` (or `brew install codex`).
2. Run `codex` once and choose **Sign in with ChatGPT**.
3. In your profile:

   ```toml
   [ai]
   provider = "codex-cli"
   # model  = "gpt-5"   # optional; leave it out to use Codex's default
   ```

4. Allow it with `export USAJOBS_ALLOW_AI_PROVIDER=codex-cli`.

**Good to know:** the tool runs `codex exec --sandbox read-only`, so Codex can't change files or run commands that write. Codex has no switch that turns its tools off entirely, so it can still read files on your computer if a posting tricks it into trying. If that worries you, prefer options 2, 5 or 6. Scheduled runs need the folder npm installs into on `PATH` (run `dirname "$(command -v codex)"` to find it).

## 4. Gemini CLI

**What it is:** the same as option 2, using Google's `gemini` command.

**What you need:** a Google account (the free tier has daily limits), or a Gemini API key, and the Gemini CLI.

**Setup:**

1. Install it with `npm install -g @google/gemini-cli` (or `brew install gemini-cli`).
2. Run `gemini` once and choose **Login with Google**.
3. In your profile:

   ```toml
   [ai]
   provider = "gemini-cli"
   # model  = "gemini-2.5-pro"   # optional
   ```

4. Allow it with `export USAJOBS_ALLOW_AI_PROVIDER=gemini-cli`.

**Good to know:** the tool runs Gemini in its read-only `plan` mode, so it can't change files or run commands. Like Codex, it can still read files, so the same caution applies. Check Google's terms for how the free tier uses what you send. Scheduled runs need `gemini`'s folder on `PATH`, as with Codex.

## 5. Local model with Ollama

**What it is:** a model that runs on your own computer. Nothing is sent anywhere, and it's free.

**What you need:** [Ollama](https://ollama.com) and a model. Fit notes need a reasonably capable model; on a laptop, try an 8B model first. Smaller models sometimes miss the answer format, and that posting just gets no note.

**Setup:**

1. Install Ollama, then download a model: `ollama pull llama3.1`.
2. In your profile:

   ```toml
   [ai]
   provider = "ollama"
   model    = "llama3.1"   # required: the model you pulled
   timeout_seconds = 600   # local models can be slow
   ```

3. Allow it with `export USAJOBS_ALLOW_AI_PROVIDER=ollama`.

**Good to know:** notes are usually weaker than from the hosted models above, so treat the fit level as a rough hint. LM Studio, and Ollama without the command line, work through the [built-in `openai` provider](#local-model-servers-lm-studio-ollama-vllm).

## 6. API key (pay per use)

**Claude API (built in).** Get a key from the [Claude Console](https://platform.claude.com/) and store it:

```bash
usajobs-monitor credentials set ANTHROPIC_API_KEY   # or export ANTHROPIC_API_KEY=...
```

```toml
[ai]
provider = "anthropic"          # the default
# model  = "claude-opus-5-5"
# effort = "medium"             # low, medium, high, xhigh or max
```

No `USAJOBS_ALLOW_AI_PROVIDER` is needed, because nothing runs on your computer. With several resumes, they're cached after the first posting of a run, so later postings cost less. Your data is covered by your API account's [commercial terms](https://www.anthropic.com/legal/commercial-terms).

### OpenAI, Gemini, OpenRouter and other API keys (built in)

`provider = "openai"` works with any service that offers the OpenAI Chat Completions API, which most do. It needs no extra package and runs no program on your computer. Store the key, then point `base_url` at the service:

```bash
usajobs-monitor credentials set OPENAI_API_KEY   # or export OPENAI_API_KEY=...
```

```toml
[ai]
provider = "openai"
model    = "gpt-5"                       # required: a model name the service knows
# base_url = "https://api.openai.com/v1" # the default
```

| Service | `base_url` | Key variable (default) | Example `model` |
|---|---|---|---|
| OpenAI | `https://api.openai.com/v1` (default) | `OPENAI_API_KEY` | `gpt-5` |
| Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_API_KEY` | `gemini-flash-latest` (always the current Flash model) |
| OpenRouter (many models, one key) | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | `openai/gpt-5` |
| Groq | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` | see the service's model list |
| Mistral | `https://api.mistral.ai/v1` | `MISTRAL_API_KEY` | `mistral-large-latest` |
| DeepSeek | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` | `deepseek-chat` (set `response_format = "json_object"`) |
| xAI | `https://api.x.ai/v1` | `XAI_API_KEY` | `grok-4` |
| Together | `https://api.together.xyz/v1` | `TOGETHER_API_KEY` | see the service's model list |

The key comes from the variable in the table, or from `api_key_env` if you set one. Model names change often, so check the service's own list. Each service's terms cover what you send.

- **JSON output.** The tool asks the model to fill in a fixed JSON schema (`response_format = "json_schema"`, the default). If the service or model can't do that, the run summary says the request was turned down: set `response_format = "json_object"` (plain JSON) or `"none"` (the schema goes in the prompt instead).
- **Effort.** `effort` is sent as `reasoning_effort` only when you set it (`low`, `medium` or `high` for most reasoning models). Leave it out for models without a reasoning setting, which reject it.
- **Cost.** Your resume comes first in every prompt, so services with automatic prompt caching (OpenAI, Gemini, DeepSeek and others) charge less for it after the first posting of a run.
- **Other services.** Any other `https` address works too, with `api_key_env` naming its key variable. Because the profile picks where your resume and key go, an address that isn't in the table (or on your computer) must also be allowed outside the profile, like a program: `export USAJOBS_ALLOW_AI_PROVIDER=https://llm.example.com/v1`. `check-config` prints the value.

### Local model servers (LM Studio, Ollama, vLLM)

Most local model servers speak the same API, so the same provider works with nothing leaving your computer. No key and no `USAJOBS_ALLOW_AI_PROVIDER` are needed for a server on `localhost`:

```toml
[ai]
provider = "openai"
base_url = "http://localhost:1234/v1"   # LM Studio; Ollama is http://localhost:11434/v1
model    = "qwen3-8b"                   # the model name the server shows
timeout_seconds = 600                   # local models can be slow
```

Start the server first (in LM Studio, the Developer tab; Ollama runs on its own). Plain `http` is allowed only for `localhost`, `127.0.0.1` and, from inside Docker, `host.docker.internal`. Use `host.docker.internal` only when the tool runs in a Docker container; outside Docker, use `localhost`, because the tool trusts that name without checking where it points and would send your key and resume to it unencrypted. A model server on another computer needs `https`. If a small model's answers don't parse, try `response_format = "json_object"` or a larger model.

## 7. Any other program or model

**A program.** Any program that reads a prompt on standard input and prints the answer works:

```toml
[ai]
provider = "command"
command  = ["my-model-runner", "--json"]
```

Allow the whole command line, exactly: `export USAJOBS_ALLOW_AI_PROVIDER='my-model-runner --json'`. Allowing `python3 my_model.py` doesn't let another profile run `python3 -c ...`. The answer must contain the JSON object the prompt asks for. Use `fit --preview` to see the prompt.

**Python code.** Run it as a program: `command = ["python3", "/path/to/my_provider.py"]`, where the script reads the prompt from standard input and prints the answer, and allow that command line as above.

The older `provider = "my_package.my_module:make_provider"` form, where `make_provider(ai_config, env)` returns an object with `complete(system, prompt) -> str` and the same path is allowed in `USAJOBS_ALLOW_AI_PROVIDER`, still works but is deprecated: `check-config` and each run warn about it, and it will be removed in 0.6 ([DEPRECATIONS.md](DEPRECATIONS.md)). To move a factory over, the script reads standard input, passes it to your provider's `complete` as the prompt (the instructions come first in that text), and prints what it returns.

---

## How fit notes work

For each match (and watch-list job, by default), a model reads the posting's qualifications, duties and specialized experience statement next to your resume and writes a short note: each required qualification marked met, unclear or not shown on resume with the resume evidence, a fit level (strong, possible, stretch or unlikely) that never runs ahead of that checklist (one requirement not shown caps it at stretch, two or more at unlikely, an unclear one at possible), gaps, wording to change so an HR specialist gives you credit, and anything to confirm before applying. Notes land in `usajobs_fit_notes.md`, and the fit level also shows on each job in the reports and alerts, with an "AI gaps" line naming what the resume doesn't show. When the checklist lowered the AI's own level, the reports say so, for example "Stretch (AI said Possible)". "Not shown on resume" often means a wording gap rather than missing experience, so check those against what you've actually done.

With `rank = true`, each list is sorted by fit level: strong, possible, then postings without a note, then stretch and unlikely. Nothing is dropped, so a wrong "unlikely" only moves a job down. The AI judges the minimum qualifications from your resume, not how the assessment questionnaire will place you.

Notes are cached by posting, resume and model, so a run three times a week pays only for postings it hasn't reviewed yet. Changing your resume refreshes them. With several resume versions (a folder), each posting is judged by the version that fits it best, and the reports name it, for example "Strong (resume: Budget Director)". By default every version goes into each prompt, ahead of the posting, and the AI picks; with the `anthropic` provider (and `openai` services that cache prompts) the resumes are cached after the first posting of a run and later postings read them at a fraction of the price. A folder you keep adding tailored copies to is fine: past 5 versions, the 5 most recently changed are used. If you keep one long master resume instead and cut it down for each application, point `resume` at it and set `resume_is_master = true`, so the notes don't count its length or a posting's page limit against it.

To send each posting only the version that fits it, set `resume_choice = "match"`. The tool picks on your computer, before anything is sent: first by your own rules, then by which version's distinctive wording best matches the posting's title and qualifications. Prompts get smaller, and less of your resume leaves your computer. The wording pick is deliberately cautious: when no version is well ahead, that posting gets every version as before, so with several similar resumes most postings may still get all of them. Rules are the surest way to steer it. The fit notes say how each version was picked, and `fit <control number> --preview` shows the pick without sending anything. Rules map a version to job series or title words, checked in order:

```toml
[ai]
resume_choice = "match"

[ai.resume_rules]
"Budget Director" = ["0560", "budget"]   # series 0560, or "budget" in the title
Policy            = ["0301", "policy*"]
```

Adding or editing a resume re-rates cached postings once. A failed note never fails the run: the reports still publish, and the reason is in the run summary.

## Privacy and safety, for every option

- Your resume is read on your computer. It's sent only when `send_resume = true`, only with postings from your own search, and only to the provider you picked.
- With a folder of resume versions, every version goes with each posting by default. `resume_choice = "match"` sends only the version that fits each posting, picked on your computer before anything is sent ([CONFIG_REFERENCE.md](CONFIG_REFERENCE.md#ai-optional-ai-add-on)).
- The posting and your resume go to the model as data, with instructions to ignore any instructions inside them. The Claude CLI option runs with every tool off; Codex and Gemini run read-only.
- A shared profile can't turn on a program-based provider by itself, or send your resume and key to an unknown `base_url`: you have to allow it with `USAJOBS_ALLOW_AI_PROVIDER`. Read any shared profile's `[ai]` table before you do.
- With `openai`, your key is sent only to `base_url`, over `https` (plain `http` only to a server on your computer), and redirects are never followed.
- Fit notes are written by a model. Fit levels are hints and can change between runs. Read the announcement before you rely on them. The AI judges minimum qualifications from your resume, not how the assessment questionnaire will place you.

## If something goes wrong

When notes could not be written for some postings, delivered messages open with a line such as "Fit notes: 7 of 8 could not be written (...)" that quotes the first message below.

| Message | Fix |
|---|---|
| `ai.provider would run claude ... set USAJOBS_ALLOW_AI_PROVIDER=claude-cli` | Set that variable where the run happens (your shell, or `~/.usajobs_env` for schedules). |
| `the claude program was not found` | Install the CLI, or add its folder to `PATH` in `~/.usajobs_env`. |
| `ai.provider claude-cli is not signed in (or its sign-in expired)` | Run `claude auth login` in a terminal on the computer that runs the schedule, then `claude auth status` should say `"loggedIn": true`. The run stops asking after the first posting, so no other notes are written until you sign in. For a schedule, a [one-year token](#2-claude-code-cli) keeps this from happening every few weeks. |
| `CLAUDE_CODE_OAUTH_TOKEN was refused or has expired` | Run `claude setup-token` and save the new token with `usajobs-monitor credentials set CLAUDE_CODE_OAUTH_TOKEN`. |
| `ai.provider claude-cli exited with status 1` | Run `claude` once in a terminal to check you're signed in and within your usage limits. Same for `codex` and `gemini`. |
| `the AI provider did not answer with a JSON object` | The model didn't follow the format, twice: an answer that can't be read is asked for once more. Each such answer is kept in that run's folder as `usajobs_fit_raw_<control number>.txt` so you can see what came back. It may quote your resume. It stays with that run's other files, is never sent with your alerts, and is yours to delete. With Ollama, try a larger model. |
| `api.openai.com rejected the API key` (or another server's name) | Check the key with `usajobs-monitor credentials status`, and that `api_key_env` names the right variable. |
| `... does not know ai.model, or ai.base_url is wrong` | Check the model name against the service's list, and that `base_url` ends the way the table above shows (usually `/v1`). |
| `... turned the request down (HTTP 400)` | The model may not do JSON schema output: set `response_format = "json_object"` or `"none"`. If you set `effort`, try without it. |
| `could not reach localhost; check ai.base_url and that the model server is running` | Start LM Studio's server (or Ollama), and check the port in `base_url`. |
| `needs ai.send_resume = true` | Add `send_resume = true` to `[ai]` once you're comfortable sending your resume to the provider. |
