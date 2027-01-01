"""Built-in providers, used when no harness.toml exists. Limits verified 2026-11-13;
qwen tpm 7000 and otpm 1000 come from the provider's 429 messages on 2026-11-13."""
CATALOG = [
    {"name": "groq-gpt-oss-120b", "account": "groq", "base_url": "https://api.groq.com/openai/v1",
     "api_key_env": "GROQ_API_KEY", "model": "openai/gpt-oss-120b",
     "rpm": 30, "rpd": 1000, "tpm": 8000, "tpd": 200000, "card_required": False,
     "body": {"reasoning_effort": "low", "max_completion_tokens": 4096},
     "body_think": {"reasoning_effort": "medium"}},
    {"name": "groq-qwen3.8-27b", "account": "groq", "base_url": "https://api.groq.com/openai/v1",
     "api_key_env": "GROQ_API_KEY", "model": "qwen/qwen3.8-27b",
     "rpm": 30, "rpd": 1000, "tpm": 7000, "otpm": 1000, "tpd": 200000, "card_required": False,
     "body": {"reasoning_effort": "none", "max_completion_tokens": 800}},
    {"name": "openrouter-nemotron-ultra", "account": "openrouter", "base_url": "https://openrouter.ai/api/v1",
     "api_key_env": "OPENROUTER_API_KEY", "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
     "rpm": 15, "rpd": 30, "card_required": False},
    # shortcut: rpm 40 is from forum reports; NVIDIA publishes no token limits. Both ids answered a tool call 2026-11-13.
    # 429s there are capacity rejections answered in 0.1 s and unrelated to our rate, so
    # rest 5 s doubling to 80 s, six in a row end it.
    {"name": "nvidia-nemotron-ultra", "account": "nvidia", "base_url": "https://integrate.api.nvidia.com/v1",
     "api_key_env": "NVIDIA_API_KEY", "model": "nvidia/nemotron-3-ultra-550b-a55b",
     "rpm": 40, "cool_s": 5, "strikes": 6, "card_required": False,
     "out_rate": 31,  # measured in 2 desktop runs: 31.0 and 46.8 tok/s, the lower
     "body": {"max_tokens": 2048, "chat_template_kwargs": {"thinking": False}},
     "body_lean": {"tool_choice": "required", "max_tokens": 1024}},
    {"name": "nvidia-minimax-m3.1-flash", "account": "nvidia", "base_url": "https://integrate.api.nvidia.com/v1",
     "api_key_env": "NVIDIA_API_KEY", "model": "minimaxai/minimax-m3.1-flash",
     "rpm": 40, "cool_s": 5, "strikes": 6, "card_required": False,
     "body": {"max_tokens": 4096},
     "body_lean": {"tool_choice": "required", "max_tokens": 1024}},
    # shortcut: rpm 10 is a guess (free-tier limits not confirmed); model id listed by the API 2026-11-13.
    {"name": "gemini-3.5-flash-lite", "account": "gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "api_key_env": "GEMINI_API_KEY", "model": "gemini-3.5-flash-lite",
     "rpm": 10, "thought_sig": "context_engineering_is_the_way_to_go", "card_required": False,
     "body": {"max_tokens": 2048, "reasoning_effort": "low"},
     "body_think": {"reasoning_effort": "medium"}},
    # Cloudflare Workers AI: 10,000 Neurons/day free, hard stop on the Free plan; tool call answered 2026-11-14.
    # shortcut: rpm 20 is from third-party trackers. Account id goes in the URL (provider skipped if unset).
    {"name": "cloudflare-gpt-oss-120b", "account": "cloudflare",
     "base_url": "https://api.cloudflare.com/client/v4/accounts/${CLOUDFLARE_ACCOUNT_ID}/ai/v1",
     "api_key_env": "CLOUDFLARE_API_TOKEN", "model": "@cf/openai/gpt-oss-120b",
     "rpm": 20, "card_required": False, "plain_messages": True,  # strict schema
     "body": {"max_tokens": 4096}},
    # Anthropic, PAID (prepaid credits): never in a run unless named in --provider (cli.select_providers). usd_cap is a
    # lifetime stop per account, counted in ~/.harness/spend.json; 100 by default (holds cover
    # each send's real worst case, and HARNESS_USD_CAP, when set, replaces it). Prices per 1M tokens (input, output) and (cache read, 5-minute cache write), 2026-11-03.
    # Its own env name: ANTHROPIC_API_KEY may belong to another tool in the same shell.
    # Sonnet: between_tools is its thinking-off setting (thinking bills as output); Opus 5.5 cannot switch thinking off,
    # so effort is its only lever. Sonnet has no body_think: an effort change drops the prompt cache. Both have a body_lean
# for runaway thinking (its effort never goes below the run's).
    # window_cap 400,000 (was `context`): the 24k weak-model window cost Sonnet its working memory (0/5 on a recorded five-task set).
    # Sonnet effort high: at medium, two benchmark runs finished in 6-7 requests without running their own code.
    # max_tokens leaves room for thinking: at 8192 and effort high, three Opus replies in a row were all thinking and
    # no content (a benchmark task, run ended stalled).
    # soft_context: (high, low) marks in real input tokens. Above high the oldest steps are removed down to low.
    # 48,000/24,000 keeps a 150-request run near 5.2M input tokens (replay of a benchmark task: 9.2M append-only);
    # starving the model costs more, so the looser pair is the default.
    # Above high, write/edit/script bodies older than three steps become stubs (results stay); whole oldest steps are
    # removed only if that is not enough. Replay of four benchmark runs: 19-26% fewer input tokens than whole-step removal
    # at 48k/24k with as many results in view.
    {"name": "anthropic-sonnet-5.5", "account": "anthropic", "base_url": "https://api.anthropic.com/v1",
     "api_key_env": "HARNESS_ANTHROPIC_API_KEY", "model": "claude-sonnet-5-5", "rpm": 50, "timeout": 600, "soft_context": (32000, 16000),
     "paid": True, "usd_cap": 100.0, "price": (2.0, 10.0), "price_cache": (0.10, 2.50),
     "card_required": True,
     "body": {"max_tokens": 16000, "thinking": {"type": "between_tools"}, "output_config": {"effort": "high"}},
     # the ramp starts at medium and raises to high only when needed, never above
     # (three tasks, medium vs high: 3/3 both, input -40%, requests -33%, wall -22%)
     "start_effort": "medium",
     # effort profiles (the provider reads `body_<mode>`); the build keeps the body (high). No body_think:
     # the think boost stays off.
     "body_low": {"output_config": {"effort": "low"}}, "body_medium": {"output_config": {"effort": "medium"}},
     # after a reply that was all thinking, the next request at the plain size (under `think` the body
     # carries 64,000); effort unchanged (mode bodies never lower it), so the cached prefix stays
     "body_lean": {"max_tokens": 16000},
     # the underthinking guard's floor in thinking tokens (the Messages API's smallest thinking budget; the
     # replies that went wrong thought 250 to 340, the plan replies of passing runs 2,079 to 4,456)
     "think_floor": 1024},
    # Sonnet 5.6: the price, window and output limit of 5.5. It refuses `between_tools` with a 400:
    # thinking is always adaptive, so the body has the size `think` gives 5.5 (64,000), and effort is its only lever. 5.5 stays
    # for comparisons with recorded runs. `display` updates: the notes it writes between tool calls arrive as thinking blocks,
    # empty unless asked for (docs: thinking/progress-updates). `stall_s`: all of its thinking may pass before any text does.
    {"name": "anthropic-sonnet-5.6", "account": "anthropic", "base_url": "https://api.anthropic.com/v1",
     "api_key_env": "HARNESS_ANTHROPIC_API_KEY", "model": "claude-sonnet-5-6", "rpm": 50, "timeout": 600, "stall_s": 300, "soft_context": (32000, 16000),
     "paid": True, "usd_cap": 100.0, "price": (2.0, 10.0), "price_cache": (0.10, 2.50),
     "card_required": True,
     "body": {"max_tokens": 64000, "thinking": {"type": "adaptive", "display": "updates"}, "output_config": {"effort": "high"}},
     "start_effort": "medium",
     "body_low": {"output_config": {"effort": "low"}}, "body_medium": {"output_config": {"effort": "medium"}},
     "body_lean": {"max_tokens": 16000},
     "think_floor": 1024},
    # effort medium for routine steps, high in think mode (first request, after a failed check, a brake or a review
    # rejection): at high throughout, thinking was two thirds of output on three benchmark runs.
    # max_tokens leaves room for thinking: at 8192 and effort high, three Opus replies in a row were all thinking and
    # no content (a benchmark task, run ended stalled).
    {"name": "anthropic-opus-5.5", "account": "anthropic", "base_url": "https://api.anthropic.com/v1",
     "api_key_env": "HARNESS_ANTHROPIC_API_KEY", "model": "claude-opus-5-5", "rpm": 50, "timeout": 600, "soft_context": (48000, 24000),
     "paid": True, "usd_cap": 100.0, "price": (4.0, 20.0), "price_cache": (0.20, 5.00),
     "card_required": True,
     "replay_thinking": True,  # send its thinking blocks back where the engine left the turn as received
     "body": {"max_tokens": 16000, "output_config": {"effort": "medium"}},
     # the plan, and everything after the first rejection or failed check, thinks harder; never above high
     "body_think": {"max_tokens": 32000, "output_config": {"effort": "high"}},
     # the retry after a reply that was all thinking: a benchmark task, five such replies cost $0.64 each (32,000
     # output tokens) and ended the run stalled at request 10. A smaller reply at the run's effort (a
     # mode body never lowers it, so the cached prefix stays); the second all-thinking reply in a row ends in a prose finish
     "body_lean": {"max_tokens": 8192},
     "think_floor": 1024},  # as Sonnet 5.5
    # shortcut: Haiku's cache prices are the usual 0.1x / 1.25x of input, not read from a price list; it is the
    # plumbing-test model (a request costs a fraction of a cent).
    {"name": "anthropic-haiku-5.5", "account": "anthropic", "base_url": "https://api.anthropic.com/v1",
     "api_key_env": "HARNESS_ANTHROPIC_API_KEY", "model": "claude-haiku-5-5", "rpm": 50, "timeout": 600,
     "paid": True, "usd_cap": 100.0, "price": (0.10, 0.50), "price_cache": (0.01, 0.125),
     # a prompt over 100K tokens bills $0.50 / $2.50 (5x; claude-api model table, cached 2026-11-03). shortcut: the
     # cache rates are scaled by the same 5x and the 100K is taken over input + cache read + cache write; check the price page
     "price_long": (100000, 5.0),
     "card_required": True,
     "body": {"max_tokens": 8192, "thinking": {"type": "disabled"}, "output_config": {"effort": "medium"}}},
]
# ModelScope left out: chat calls need a bound Alibaba Cloud account (401).
# Mistral left out: its free tier requires opting into training on prompts.
# OpenCode Zen left out: its free models answer API calls with 429 FreeUsageLimitError (app-only), seen 2026-11-14.

# Per-entry capability records (`caps`, harness/caps.py schema; `api`, `context`, `patient`, `vision` and
# `trains_on_data` moved there or into the profile), the working bound `window_cap` (the effective
# context; never raised here) and the profile keys write_echo / prove (the earlier `soft_context` and
# `PROVE * patient` rules made explicit). The engine reads them through harness/caps.py. `src` names where each value
# comes from: a bracketed id or MX is a note on the provider's documentation, meas is our own run logs. A source starting "unverified" marks a value no one has checked.
from .caps import merge  # noqa: E402

_UP, _US, _D = "unverified: probe", "unverified: shapecheck", "the provider's documentation"


_OA = {"wire": "openai", "window": 24000, "out_max": 4096,
       "cache": {"kind": "none", "ttl_s": None, "min_prefix": None, "read_mult": None, "write_mult": None, "free_tier": False},
       "server_edit": {"tool_results": False, "thinking": False}, "stream": False,
       "thinking": {"kind": "none", "off": "never", "shares_out": False}, "replay": "never",
       "effort": {"levels": [], "ceiling": None, "path": None, "per_message": "unverified"},
       "parallel": {"supported": "unverified", "off": None}, "forced_choice": "unverified", "tool_args": "unverified",
       "refusal": "unverified", "vision": False, "trains_on_data": "unverified", "cpt": 4.0}
_AN = {"wire": "anthropic", "window": 1000000, "out_max": 128000,
       "cache": {"kind": "explicit", "ttl_s": 300, "min_prefix": 512, "read_mult": 0.05, "write_mult": 1.25, "free_tier": False},
       "server_edit": {"tool_results": True, "thinking": True}, "stream": True,
       "thinking": {"kind": "adaptive", "off": "between_tools", "shares_out": True}, "replay": "allowed",
       "effort": {"levels": ["low", "medium", "high", "xhigh", "max"], "ceiling": "high", "path": "output_config.effort",
                  "per_message": "unverified"},
       "parallel": {"supported": True, "off": "disable_parallel_tool_use"}, "forced_choice": False,
       "tool_args": "reliable", "refusal": "stop_reason", "vision": True, "trains_on_data": False, "cpt": 2.3}
_SRC_AN = {"wire": "catalog", "window": "[A1]", "out_max": "[A1]", "cache.kind": "[A2]", "cache.ttl_s": "[A2]",
           "cache.min_prefix": "[A2]", "cache.read_mult": "[A2]", "cache.write_mult": "[A2]", "cache.free_tier": "paid only",
           "server_edit.tool_results": "[A4] provider.CLEAR comment", "server_edit.thinking": "[A4]", "stream": "provider SSE parser",
           "thinking.kind": "[A7]", "thinking.off": "[A7][A1]", "thinking.shares_out": "[A3]", "replay": "[A6][TL Q2]",
           "effort.levels": "[A7]", "effort.ceiling": "owner rule: Opus effort high only", "effort.path": "provider",
           "effort.per_message": _UP, "parallel.supported": "[A5]", "parallel.off": "[A5]", "forced_choice": "[A6]",
           "tool_args": "[A9]; meas 0 bad args in 3,958 requests", "refusal": "provider _from_anthropic; meas 35 refusals",
           "vision": "catalog", "trains_on_data": "[A11]", "cpt": "meas: Sonnet calibration 1.96-2.68 over 9 runs (MX Q5)"}
_SRC_OA = {k: _D for k in _SRC_AN} | {"wire": "catalog", "stream": "SSE parsers on both wires; off until a live check passes for the entry",
                                       "server_edit.tool_results": "the provider's documentation", "server_edit.thinking": "the provider's documentation",
                                       "replay": _D, "effort.per_message": _UP, "trains_on_data": "the provider's terms"}


def _caps(base, srcs, over=None, unv=(), why=None):
    c = merge(base, over or {})
    s = {**srcs, **{k: _UP for k in unv}, **(why or {})}
    c["src"] = s
    return c


_GPT_OSS = ["window", "out_max", "cache.write_mult", "cache.free_tier", "thinking.off", "thinking.shares_out", "effort.levels",
            "parallel.supported", "forced_choice", "vision", "cpt"]
_PROBE_ALL = ["window", "out_max", "cache.kind", "thinking.kind", "thinking.off", "thinking.shares_out", "effort.levels",
              "parallel.supported", "forced_choice", "tool_args", "vision", "cpt"]
_CAPS = {
    "groq-gpt-oss-120b": _caps(_OA, _SRC_OA, {"cache": {"kind": "implicit", "ttl_s": 7200, "min_prefix": 1024, "read_mult": 0.5,
                                                         "write_mult": 1.0, "free_tier": True},
                                              "thinking": {"kind": "hidden", "off": "effort_none", "shares_out": True},
                                              "effort": {"levels": ["low", "medium", "high"], "ceiling": "medium", "path": "reasoning_effort"},
                                              "tool_args": "server_rejects"}, _GPT_OSS,
                               {"cache.kind": "[S1]", "cache.ttl_s": "[S1] ~7200", "cache.min_prefix": "[S1]", "cache.read_mult": "[S1]",
                                "effort.ceiling": "catalog body_think", "effort.path": "catalog body",
                                "tool_args": "meas: 16 tool_use_failed 400s"}),
    "groq-qwen3.8-27b": _caps(_OA, _SRC_OA, {"out_max": 800, "cache": {"free_tier": False},
                                              "thinking": {"kind": "levels", "off": "effort_none", "shares_out": False},
                                              "effort": {"levels": ["none"], "ceiling": None, "path": "reasoning_effort"}},
                              ["window", "out_max", "thinking.shares_out", "forced_choice", "parallel.supported", "tool_args", "vision",
                               "cpt", "cache.free_tier"],
                              {"cache.kind": "[S1] lists gpt-oss only", "thinking.kind": "catalog body", "thinking.off": "catalog body",
                               "effort.levels": "catalog body", "effort.path": "catalog body"}),
    "openrouter-nemotron-ultra": _caps(_OA, _SRC_OA, None, _PROBE_ALL + ["cache.free_tier"], {"cache.kind": "[R1] " + _UP}),
    "nvidia-nemotron-ultra": _caps(_OA, _SRC_OA, {"out_max": 2048, "thinking": {"kind": "levels", "off": "template"}},
                                   ["window", "out_max", "cache.kind", "thinking.shares_out", "parallel.supported", "tool_args", "vision",
                                    "cpt", "cache.free_tier"],
                                   {"cache.kind": "[N1] " + _UP, "thinking.kind": "catalog body chat_template_kwargs",
                                    "thinking.off": "catalog body chat_template_kwargs", "forced_choice": "body_lean keeps tool_choice required",
                                    "tool_args": "meas: 0 bad args in 2,409 (" + _UP + ")"}),
    "nvidia-minimax-m3.1-flash": _caps(_OA, _SRC_OA, None, _PROBE_ALL + ["cache.free_tier"],
                                       {"cache.kind": "[N1] " + _UP, "tool_args": "meas: 0 bad args in 118 (" + _UP + ")"}),
    "gemini-3.5-flash-lite": _caps(_OA, _SRC_OA, {"window": 1048576, "out_max": 65536,
                                                   "cache": {"kind": "implicit", "min_prefix": 4096, "free_tier": False},
                                                   "thinking": {"kind": "levels", "off": "never", "shares_out": True}, "replay": "required",
                                                   "effort": {"levels": ["minimal", "low", "medium", "high"], "ceiling": "medium",
                                                              "path": "reasoning_effort"},
                                                   "parallel": {"supported": True}, "tool_args": "reliable", "trains_on_data": True},
                                   ["out_max", "cache.min_prefix", "cache.ttl_s", "cache.read_mult", "cache.write_mult", "thinking.off",
                                    "forced_choice", "vision", "cpt"],
                                   {"window": "MX Q3 S2", "cache.kind": "[G2]", "cache.free_tier": "MX d3", "thinking.kind": "[G3]",
                                    "thinking.shares_out": "[G3]; 38 of 227 replies empty at the real cap", "replay": "[G3] thought signature",
                                    "effort.levels": "[G3]", "effort.ceiling": "catalog body_think", "effort.path": "catalog body",
                                    "parallel.supported": "[G4]", "tool_args": "meas: 0 bad in 2,591", "trains_on_data": "[G5]"}),
    "cloudflare-gpt-oss-120b": _caps(_OA, _SRC_OA, {"thinking": {"kind": "hidden"}, "tool_args": "unreliable"},
                                     ["window", "out_max", "cache.kind", "cache.free_tier", "thinking.kind", "thinking.off",
                                      "thinking.shares_out", "forced_choice", "parallel.supported", "vision", "cpt"],
                                     {"tool_args": "meas: 18 unparsable of 228", "effort.levels": "catalog body sets none"}),
}
_AN_OVR = {"anthropic-sonnet-5.5": {"forced_choice": False},
           "anthropic-sonnet-5.6": {"thinking": {"off": "never"}, "forced_choice": False},
           "anthropic-opus-5.5": {"thinking": {"off": "never"}, "forced_choice": False},
           "anthropic-haiku-5.5": {"cache": {"read_mult": 0.1}, "thinking": {"off": "disabled"}, "forced_choice": True}}
_AN_WHY = {"anthropic-opus-5.5": {"server_edit.tool_results": _US, "server_edit.thinking": _US, "cpt": _UP},
           "anthropic-haiku-5.5": {"server_edit.tool_results": _US, "server_edit.thinking": _US, "cpt": _UP,
                                   "cache.read_mult": "[A2] default (catalog: assumed)"}}
for _n, _o in _AN_OVR.items():
    _CAPS[_n] = _caps(_AN, _SRC_AN, _o, why=_AN_WHY.get(_n))
# window_cap = today's effective context: Sonnet and Opus 400,000 (their old `context`), groq int(0.8 * tpm), else 24,000
_CAP_WINDOW = {"groq-gpt-oss-120b": 6400, "groq-qwen3.8-27b": 5600, "anthropic-sonnet-5.5": 400000, "anthropic-sonnet-5.6": 400000,
               "anthropic-opus-5.5": 400000}
for _n in ("groq-gpt-oss-120b", "groq-qwen3.8-27b", "gemini-3.5-flash-lite", "cloudflare-gpt-oss-120b"):
    _CAPS[_n]["stream"], _CAPS[_n]["src"]["stream"] = True, "live check: tool call, finish and usage arrive"
for _p in CATALOG:
    _p["caps"], _p["window_cap"] = _CAPS[_p["name"]], _CAP_WINDOW.get(_p["name"], 24000)
    _big = _p["name"] in ("anthropic-sonnet-5.5", "anthropic-sonnet-5.6", "anthropic-opus-5.5")
    _p["write_echo"], _p["prove"] = not _big, _big
