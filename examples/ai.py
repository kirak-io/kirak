"""
Example 11 (AI): AI Integration

Demonstrates the Kirak AI module with pydantic-ai:

  - One-shot text generation via prompt()
  - Agent runs via run_agent() with tools and conversation history
  - Using AI inside hooks for automatic content enrichment

Prerequisites:
    pip install "kirak[ai-openai]"    # OpenAI
    pip install "kirak[ai-anthropic]" # Anthropic
    pip install "kirak[ai-google]"    # Google Gemini

kirak.json (required for FastAPI app integration):
    {
      "modules": ["ai"],
      "ai": {
        "default_model": "openai:gpt-4o-mini"
      }
    }
"""

import asyncio
from pydantic_ai import RunContext
from kirak.ai.ai import AI
from kirak.ai import KirakDeps
from kirak.core.exceptions import KirakException


# ---------------------------------------------------------------------------
# 1. Enable the AI module in an app
# ---------------------------------------------------------------------------
# Add "ai" to modules in kirak.json:
#
#   { "modules": ["ai"], "ai": { "default_model": "openai:gpt-4o-mini" } }
#
# Configuration via environment variables:
#
#   OPENAI_API_KEY=sk-...
#   ANTHROPIC_API_KEY=sk-ant-...
#   GOOGLE_API_KEY=AIza...
#
# Provider selection is a model string: "provider:model-name"
# Examples: "openai:gpt-4o", "anthropic:claude-haiku-4-5-20251001", "google:gemini-3.1-flash-lite"


# ---------------------------------------------------------------------------
# 2. One-shot prompt
# ---------------------------------------------------------------------------

async def example_prompt():
    ai = AI()

    try:
        result = await ai.prompt({
            "prompt": "Explain what an API is in one sentence.",
            "model": "openai:gpt-4o-mini",
            "max_tokens": 60,
            "temperature": 0.5,
        })
    except KirakException as e:
        print("Error:", e.message)
        return

    print("Output:", result["data"]["output"])
    print("Model:", result["data"]["model"])
    print("Tokens:", result["data"]["usage"]["total_tokens"])
    print("Cost USD:", result["data"]["usage"]["cost_usd"])


# ---------------------------------------------------------------------------
# 3. Hooks -- enrich content automatically on creation
# ---------------------------------------------------------------------------

# Pass this function as on_kirak_ready=setup_hooks to create_kirak_app().
# `kirak` is the live Kirak instance provided by the framework.

async def setup_hooks(kirak):
    """Register a hook that auto-summarizes new reviews using AI."""

    @kirak.on("reviews").hook("after_create")
    async def auto_summarize(result):
        if not result.get("success"):
            return result

        review_id = (result.get("data") or [{}])[0].get("id")
        if not review_id:
            return result

        review = await kirak.fetch("reviews", {"id": review_id})
        if not review.get("data"):
            return result

        body = review["data"][0].get("body", "")
        if not body:
            return result

        try:
            summary = await kirak.ai.prompt({
                "prompt": f"Summarize this review in 15 words or fewer:\n\n{body}",
                "max_tokens": 30,
                "temperature": 0.3,
            })
        except KirakException:
            return result

        await kirak.update("reviews", {
            "where": {"id": review_id},
            "data": {"summary": summary["data"]["output"]},
        })

        return result


# ---------------------------------------------------------------------------
# 4. Agent tools
# ---------------------------------------------------------------------------
# Declare tools with @kirak.agent("name").tool. Tools are auto-merged when the
# agent is run by name (requires an agent definition in agents_dir).

async def example_agent_inline(kirak):
    @kirak.agent("customer-support").tool
    async def get_order(ctx: RunContext[KirakDeps], order_id: str) -> dict:
        """Look up an order by ID."""
        return {"id": order_id, "status": "shipped", "total": 49.99}

    try:
        result = await kirak.ai.run_agent({
            "agent": "customer-support",
            "prompt": "What is the status of order ORD-123?",
        })
    except KirakException as e:
        print("Error:", e.message)
        return

    print("Agent output:", result["data"]["output"])


# Declarative agents: place agent JSON files in agents/ (fixed directory name,
# not configurable). Kirak loads every *.json in agents/ at startup.
#
# File layout:
#   agents/customer-support.json   -- agent definition (see docs/modules/ai.md)
#
# kirak.json (no agents_dir or tools_dir keys -- they do not exist):
#   {
#     "modules": ["ai"],
#     "ai": {
#       "default_model": "openai:gpt-4o-mini"
#     }
#   }
#
# Python function tools are registered via @kirak.agent("name").tool in
# on_kirak_ready. Native Kirak tools ("customer.fetch") are listed directly in
# the agent JSON under "tools".


# ---------------------------------------------------------------------------
# 5. Running a named agent (declarative)
# ---------------------------------------------------------------------------

async def example_run_named_agent(kirak):
    try:
        result = await kirak.ai.run_agent({
            "agent": "customer-support",   # matches "name" in agents/customer-support.json
            "prompt": "I need a refund for order ORD-456. It arrived damaged.",
        })
    except KirakException as e:
        print("Error:", e.message)
        return

    data = result["data"]
    if data.get("status") == "approval_required":
        # process_refund has requires_confirmation=true; human must approve
        approval_id = data["approval_id"]
        print(f"Approval required. Resume via POST /ai/agents/<name>/resume with approval_id={approval_id}")
    else:
        print("Output:", data["output"])
        print("Cost USD:", data["usage"]["cost_usd"])


# ---------------------------------------------------------------------------
# 6. FastAPI integration -- auto-mounted endpoints
# ---------------------------------------------------------------------------
# When "ai" is in modules, these endpoints are mounted automatically:
#
#   POST /ai/prompt               -- one-shot LLM call
#   GET  /ai/agents               -- list loaded agent definitions
#   POST /ai/agents/{name}/run    -- run a named agent
#   POST /ai/agents/{name}/resume -- resume a named agent run
#
# All endpoints require a valid JWT bearer token.
# Run history is in the monitoring module: GET /monitoring/ai/runs (monitoring token).
#
# Example:
#   curl -X POST http://localhost:8000/ai/prompt \
#        -H "Authorization: Bearer <token>" \
#        -H "Content-Type: application/json" \
#        -d '{"prompt": "Hello world", "model": "openai:gpt-4o-mini"}'


if __name__ == "__main__":
    asyncio.run(example_prompt())
