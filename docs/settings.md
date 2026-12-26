# Settings

The service reads its settings from environment variables when it starts. It never reads a `.env` file by itself. [`.env.example`](../.env.example) lists the same names, for tools that can load such a file.

A wrong value stops the start, and the message names the setting but never its value. A change needs a restart.

"Needed" means that the service does not start without it.

## Always

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `ACCESS_CONFIG_PATH` | Yes | none | The path of your file with departments, roles and path rules, or the word `demo` for the demo rules. The commands need it as well: give them the same value. See [Data sources](data-sources.md#using-a-customers-documents). |
| `API_TOKEN_SECRET` | Yes | none | Signs the tokens of people who are signed in. At least 32 bytes, random and secret. Changing it signs everyone out. |

## The model

Questions and the passages found for them are sent to the model provider. Groq is used unless you choose another one. For Anthropic or OpenAI, first install the packages: `pip install --no-deps --require-hashes -r requirements-providers.txt`. Give the service and `ask --answer` the same values.

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `MODEL_PROVIDER` | No | `groq` | `groq`, `anthropic` or `openai`, in small letters. Any other value stops the start: another provider is never used instead. |
| `MODEL_NAME` | For Anthropic and OpenAI | `openai/gpt-oss-120b` | The model, by the provider's own name for it. The default is for Groq only. Price, speed and data storage differ between models, so check them before you choose. |
| `MODEL_ADDRESS` | No | the provider's own | Another server for the same kind of requests, such as your own model. It must start with `https://`; `http://` is accepted only for this machine, and then no proxy is used. Give the final address: a redirect is an error. |
| `GROQ_API_KEY` | For Groq | none | The key for Groq. |
| `ANTHROPIC_API_KEY` | For Anthropic | none | The key for Anthropic. |
| `OPENAI_API_KEY` | For OpenAI | none | The key for OpenAI, or for your own server. If your server checks no key, enter any word. |

**Your own model:** use `openai` and the address of a server that offers OpenAI's Responses API, with `/v1` at the end, such as `http://localhost:11434/v1`.

**Before you use Anthropic, OpenAI or your own model:**

- **No live call has been made to Anthropic or OpenAI.** The code was tested with their real libraries against a server on our own computer. Ask a few questions yourself before others use it.
- **Some models may refuse the setting "low" for thinking,** which is always sent. Then every question ends with an error, although the service starts. Choose another model.
- **The first question may be slower,** because the provider prepares the form of the reply then. After 8 seconds it ends with an error.
- **Self-hosted servers have not been tried.** Ollama and vLLM document the Responses API. Whether they follow the form of the reply and the setting for thinking is unconfirmed, and for other servers everything is.

**OpenAI's own settings `OPENAI_ORG_ID` and `OPENAI_PROJECT_ID` still apply.** They choose which organisation and project of your account the questions belong to.

**What the providers keep,** as their documentation said on 25 December 2026. Check the terms of your own contract: they can change, and they can differ for your account or model.

| Provider | Questions and passages |
| --- | --- |
| [Groq](https://console.groq.com/docs/your-data) | Not kept by default. Can be kept for up to 30 days to repair failures or investigate abuse. You can switch this off in your Groq account. |
| [Anthropic](https://platform.claude.com/docs/en/manage-claude/api-and-data-retention) | Not kept by default. Some models, such as Claude Opus 5.6, require 30 days. Content flagged by its safety systems can be kept for up to 2 years. |
| [OpenAI](https://developers.openai.com/api/docs/guides/your-data) | We ask it not to store them (`store: false`). It still keeps logs against abuse, which can hold them, for up to 30 days by default. |

## Signing in

One of the two ways is needed. Both can be on together.

### Company sign-in

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `OIDC_ISSUER` | For company sign-in | none | The `https` address of your sign-in provider. |
| `OIDC_CLIENT_ID` | For company sign-in | none | The ID that the provider gave this service. |
| `OIDC_CLIENT_SECRET` | For company sign-in | none | The secret that belongs to that ID. |
| `OIDC_REDIRECT_URI` | For company sign-in | none | The address of this service that ends in `/auth/oidc/callback`. Register the same one with the provider. |
| `OIDC_GROUP_ROLES` | For company sign-in | none | Which group gets which role, as JSON: `[{"group": "...", "role": "hr"}]`. For a person in several groups, the first one listed decides. Nobody without a listed group can sign in. |
| `OIDC_UI_URL` | For company sign-in | none | The address of the chat page, to which the browser returns after signing in. If this service delivers the page, it is the service's own address, such as `https://thalven.example.org/`. |
| `OIDC_GROUPS_CLAIM` | No | `groups` | The field of the provider's token that holds the groups. |
| `OIDC_USER_CLAIM` | No | `sub` | The field that identifies a person. Keep `sub`: an email address can change or pass to somebody else. |

### Local accounts

Meant for development and emergencies.

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `API_LOCAL_ACCOUNTS` | For local accounts | off | `1` switches them on, `0` or nothing means off. |
| `API_USERS_JSON` | For local accounts | none | Each name with its `password_hash` and `role`, as JSON. Make the hash with `python -m src.cli hash-password`, which asks for at least 15 characters. Plain passwords, damaged hashes and hashes with other settings stop the start. If we raise the settings later, every local password needs a new hash. |

### Ending somebody's access

An administrator can end all sign-ins of one person at once, without a restart. See [the steps](02-design.md#66-ending-a-persons-access).

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `API_ADMIN_KEYS_JSON` | No | off | Each administrator's name with the hash of their own key, as JSON: `{"sara": "..."}`. Make a key and its hash with `python -m src.cli admin-key`. Nothing means that the address `/admin/end-access` does not exist. Block `/admin` at the proxy for everyone outside the administrators' network. |

## Documents

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `CHUNK_DB_PATH` | No | `data/chunks.db` | The database that the service reads. The commands do not read this setting: give them the same file with `--db`. |

## The chat page

Off by default. The [README](../README.md#open-the-chat-page) shows how to build the page.

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `PAGE_DIR` | No | off | The folder of the finished page, usually `ui/dist`. The service then shows the page at its own address. Everything in this folder becomes public, so a folder that holds anything else stops the start. After building the page again, restart the service. |

## Search by meaning

Off by default. The packages, the model files and the steps are in the [README](../README.md#search-by-meaning-optional). Give `ingest`, `ask` and the service the same two values. Otherwise changed pages get no vectors, and the service refuses its next start.

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `EMBEDDINGS_ENABLED` | No | off | `1` switches it on, `0` or nothing means off. Questions that match no word then also reach the model provider. |
| `EMBEDDINGS_MODEL_DIR` | For search by meaning | none | The folder with the model files. A missing or changed file stops the start. |

## The log

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `QUERY_LOG_PATH` | No | `logs/queries.jsonl` | The file for questions and sign-ins. One file belongs to one running service. On Windows, restrict its folder to the account that runs the service. |
| `QUERY_LOG_CONTENT` | No | off | `1` also stores the text of questions and answers. Everything else means off. The log then holds confidential text. |

## Limits

Each one is a whole number above 0. The counts are kept in memory, so a restart sets them back to zero.

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `LIMIT_QUESTIONS_PER_MINUTE` | No | 20 | Questions one person may ask in a minute. |
| `LIMIT_QUESTIONS_AT_ONCE_PER_USER` | No | 2 | Questions of one person that are answered at the same time. |
| `LIMIT_QUESTIONS_AT_ONCE` | No | 20 | Questions of all people that are answered at the same time. More are refused, so raise it for a large group. |
| `LIMIT_TOKENS_PER_DAY_PER_USER` | No | 200,000 | Model tokens one person may use in a day (UTC). |
| `LIMIT_TOKENS_PER_DAY` | No | 5,000,000 | Model tokens all people together may use in a day (UTC). |
| `LIMIT_SIGN_INS_WAITING` | No | 500 | People who may wait for a sign-in place, for each way to sign in. |
| `LIMIT_SIGN_IN_WAIT_SECONDS` | No | 10 | How long they wait before they are refused. |
| `LIMIT_REQUEST_BODY_SECONDS` | No | 10 | How long the content of a request may take to arrive. A slower one is refused. |

## For developers

| Setting | Needed | Default | What it does |
| --- | --- | --- | --- |
| `API_DOCS` | No | off | `1` switches on the pages that describe the API: `/docs`, `/redoc` and `/openapi.json`. `0` or nothing means off. |
