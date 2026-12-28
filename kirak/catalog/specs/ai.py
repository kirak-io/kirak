# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""AI module and the model providers agents can use."""
from kirak.catalog.types import (
    ARRAY,
    BOOLEAN,
    INTEGER,
    NUMBER,
    OBJECT,
    STRING,
    WRITE,
    AIModelProviderSpec,
    ModuleSpec,
    OperationSpec,
    ParamSpec,
)

MODEL_PROVIDERS = (
    AIModelProviderSpec(
        name="openai",
        website="https://openai.com/",
        prefixes=("openai", "openai-chat", "openai-responses"),
        pip_extra="ai-openai",
        install_check="openai",
        api_key_env=("OPENAI_API_KEY",),
    ),
    AIModelProviderSpec(
        name="anthropic",
        website="https://www.anthropic.com/",
        prefixes=("anthropic",),
        pip_extra="ai-anthropic",
        install_check="anthropic",
        api_key_env=("ANTHROPIC_API_KEY",),
    ),
    AIModelProviderSpec(
        name="google",
        website="https://gemini.google.com/",
        prefixes=("google-gla", "google"),
        pip_extra="ai-google",
        # pydantic-ai's Google models import google.genai (the google-genai package).
        install_check="google.genai",
        api_key_env=("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    ),
    AIModelProviderSpec(
        # OpenAI models on Amazon Bedrock (gpt-oss), on Bedrock's OpenAI-compatible endpoints
        # through the OpenAI SDK. Also needs AWS_REGION (or AWS_DEFAULT_REGION).
        name="bedrock_mantle",
        website="https://aws.amazon.com/bedrock/",
        prefixes=("bedrock-mantle",),
        pip_extra="ai-openai",
        install_check="openai",
        api_key_env=("AWS_BEARER_TOKEN_BEDROCK",),
    ),
)

_PROMPT = ParamSpec("prompt", STRING, "The user message. \"message\" is accepted as an alias.", required=True)
_ATTACHMENTS = ParamSpec(
    "attachments", ARRAY, "Files sent to the model after the prompt, each {\"path\": <storage path>} with an "
    "optional \"provider\" (storage instance). Read from the app's storage as the caller; at most 10, up to "
    "10 MB each; JPEG, PNG, GIF, WebP or PDF, and only types the model reads (else 400 VALIDATION_ERROR). "
    "A missing file is 404 NOT_FOUND.", items=OBJECT)

# run_agent's data (kirak/ai/ai.py _run_agent). "output" is typed per agent where the agent is
# known (an MCP tool that fixes "agent"): its output_schema class, else text.
# Tokens and cost of a run or prompt (kirak/ai/agent_loop.py build_usage_dict)
_USAGE = {
    "type": "object",
    "description": "Tokens used and cost.",
    "properties": {
        "input_tokens": {"type": ["integer", "null"], "examples": [412]},
        "output_tokens": {"type": ["integer", "null"], "examples": [128]},
        "total_tokens": {"type": "integer", "examples": [540]},
        "requests": {"type": ["integer", "null"], "description": "Calls to the model.", "examples": [1]},
        "cost_usd": {"type": ["number", "null"], "description": "Null when the model has no known price "
                     "(see ai.model_prices).", "examples": [0.00093]},
        "cached_input_tokens": {"type": ["integer", "null"], "examples": [0]},
        "thinking_tokens": {"type": ["integer", "null"], "examples": [0]},
        "thinking_cost_usd": {"type": ["number", "null"], "examples": [None]},
    },
}
_OUTPUT = {"description": "The answer: text, or an object shaped by output_schema.",
           "examples": ["Your order ships on Monday."]}
_MODEL = {"type": "string", "description": "The model that answered.", "examples": ["openai:gpt-5-mini"]}

RUN_AGENT_RESULT = {
    "type": "object",
    "properties": {
        "output": {**_OUTPUT, "description": "The agent's answer: text, or an object shaped by the agent's "
                   "output_schema."},
        "model": _MODEL,
        "usage": _USAGE,
        "trace": {"type": "array", "description": "The run's model turns and tool calls."},
        "conversation_id": {"type": "string", "description": "The conversation, when the run is part of one."},
        "review": {"type": "object", "description": "The reviewer's score, for agents with a quality_rubric."},
        "status": {"type": "string", "description": "\"approval_required\" (with approval_id) while a tool call "
                   "waits for approval; \"cancelled\" after it was declined. Absent on a finished run."},
        "approval_id": {"type": "string", "description": "Resume the paused run with it."},
    },
}

OPERATIONS = (
    OperationSpec(
        "run_agent", "Run a named agent from agents/*.json. Its tools may change data; a tool that needs "
        "approval pauses the run and returns an approval_id. Other keys are the agent's own input_schema "
        "fields.", effect=WRITE, additional_params=True,
        params=(
            ParamSpec("agent", STRING, "The agent's name.", required=True),
            _PROMPT,
            _ATTACHMENTS,
            ParamSpec("conversation_id", STRING, "Continue this conversation: an id a previous run returned, for a conversation the caller may continue (else 404 CONVERSATION_NOT_FOUND). Agents with conversation on."),
            ParamSpec("new_conversation", BOOLEAN, "Start a conversation; Kirak generates its id and returns it."),
            ParamSpec("instructions", STRING, "Extra instructions added to the agent's own for this run."),
            ParamSpec("context", OBJECT, "Values the agent's tools can read."),
            ParamSpec("max_budget_usd", NUMBER, "Cost cap for this run, at most the agent's max_budget_usd (a higher "
                      "value is refused). Default: the agent's max_budget_usd."),
        ),
        result=RUN_AGENT_RESULT,
    ),
    OperationSpec(
        "prompt", "One LLM call with no tools and no history.",
        params=(
            _PROMPT,
            _ATTACHMENTS,
            ParamSpec("instructions", STRING, "System prompt."),
            ParamSpec("model", STRING, "\"<provider>:<model>\". Default: ai.default_model."),
            ParamSpec("output_schema", OBJECT, "JSON Schema of a structured answer."),
            ParamSpec("temperature", NUMBER, "Sampling temperature."),
            ParamSpec("max_tokens", INTEGER, "Largest answer, in tokens."),
        ),
        result={"type": "object", "properties": {"output": _OUTPUT, "model": _MODEL, "usage": _USAGE},
                "required": ["output", "model", "usage"]},
    ),
)

MODULE = ModuleSpec(
    name="ai",
    summary="LLM prompts and agents (defined in agents/*.json) with native Kirak tools, conversations, "
            "cost caps and review loops, on pydantic-ai.",
    pip_extra="ai",
    install_check="pydantic_ai",
    manifest_section="ai",
    models_file="ai/ai_models.json",
    hook_model="ai",
    operations=OPERATIONS,
    api_notes=(
        "`GET /agents` lists the agents. Each agent's `access` (Guest, User, Admin or System) "
        "decides who may run it; the default is User, a signed-in caller.",
    ),
)
