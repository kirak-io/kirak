"""
Vector RAG -- an Agent That Answers From Your Documents

Stores text in a vector index and gives an agent a search tool over it (agentic RAG): the
agent decides when to search; Kirak has no fixed retrieval pipeline.

    1. POST /api/kb/setup      (admin)  create the index once
    2. POST /api/kb/documents  (admin)  add documents -- Kirak embeds the text for you
    3. POST /ai/agents/knowledge-base/run   {"prompt": "How long do refunds take?"}

The agent (agents/knowledge-base.json) gets one tool, search_knowledge_base, registered
below with @kirak.agent("knowledge-base").tool. pydantic-ai builds the tool's name and
parameter schema from the function signature. The tool runs as the user who started the
agent run, so the Vector module's access rules apply (reads need any logged-in user).

A Python tool is used here because it pins the index and trims the results. The shorter
alternative is a native tool in the agent file, with no Python at all:
"tools": {"search_docs": {"operation": "vector.search", "fixed": {"index": "kb"}}} -- see docs/modules/vector.md.

kirak.json (examples/kirak.json has the "vector" section; add "ai" and "vector" to its "modules"):

    {
      "modules": ["ai", "vector"],
      "ai": {"default_model": "openai:gpt-4o-mini"},
      "vector": {
        "store":     {"default_provider": "pine",
                      "providers": {"pine": {"type": "pinecone", "cloud": "aws", "region": "us-east-1"}}},
        "embedding": {"default_provider": "openai",
                      "providers": {"openai": {"type": "openai", "model": "text-embedding-3-small"}}}
      }
    }

.env (secrets only):

    KIRAK_VECTOR_STORE_PINE_API_KEY=...        # Pinecone
    KIRAK_VECTOR_EMBEDDING_OPENAI_API_KEY=...  # embeddings
    OPENAI_API_KEY=...                         # the agent's own model (read by the OpenAI SDK)

To extract text from PDFs or Word files first, see document_ingestion_recipe.py.
"""

import logging
from typing import Any, Dict, List

from fastapi import Body, Request
from pydantic_ai import RunContext

from kirak import create_kirak_app
from kirak.ai import KirakDeps
from kirak.core.context import set_request_context

logging.basicConfig(level=logging.INFO)

INDEX = "knowledge-base"
DIMENSIONS = 1536  # text-embedding-3-small


async def on_kirak_ready(kirak):
    @kirak.agent("knowledge-base").tool
    async def search_knowledge_base(ctx: RunContext[KirakDeps], question: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """Search the knowledge base. Returns the most relevant passages with their source."""
        result = await kirak.vector.search({"index": INDEX, "text": question, "top_k": top_k})
        return [
            {"source": (m.get("metadata") or {}).get("source"), "text": (m.get("metadata") or {}).get("text"),
             "score": m["score"]}
            for m in result["data"]["matches"]
        ]


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=on_kirak_ready,
)


@app.post("/api/kb/setup")
async def setup_index(request: Request):
    """Create the index (admin or system caller). Fails with 409 if it already exists."""
    set_request_context(request)  # lets the Vector module identify the caller
    return await app.get_kirak().vector.create_index({"name": INDEX, "dimensions": DIMENSIONS})


@app.post("/api/kb/documents")
async def add_documents(request: Request, documents: List[Dict[str, str]] = Body(...)):
    """
    Add documents (admin or system caller): [{"id": "faq-1", "source": "faq", "text": "..."}].
    The text is embedded by the embedding provider and also kept in metadata, so search
    results can quote it.
    """
    set_request_context(request)
    return await app.get_kirak().vector.upsert({
        "index": INDEX,
        "vectors": [
            {"id": d["id"], "text": d["text"], "metadata": {"source": d.get("source", ""), "text": d["text"]}}
            for d in documents
        ],
    })


if __name__ == "__main__":
    import uvicorn

    print("Vector RAG Example")
    print("Docs: http://localhost:8000/docs")
    print("Add 'ai' and 'vector' to modules in kirak.json, set the three keys in .env, then:")
    print("  POST /api/kb/setup, POST /api/kb/documents, POST /ai/agents/knowledge-base/run")
    uvicorn.run("vector_rag:app", host="0.0.0.0", port=8000, reload=True)
